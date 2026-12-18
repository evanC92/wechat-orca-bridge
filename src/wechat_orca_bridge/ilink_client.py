"""Tencent official iLink Bot / ClawBot HTTP client, QR login, and CDN media handler."""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlencode, urlparse, urlunparse, parse_qsl

import httpx
import qrcode

from . import BOT_AGENT, CHANNEL_VERSION, ILINK_APP_ID, ILINK_CLIENT_VERSION
from .config import AccountCredentials, DEFAULT_BASE_URL, DEFAULT_CDN_BASE_URL
from .crypto import aes_ecb_decrypt, aes_ecb_encrypt, aes_ecb_padded_size, parse_cdn_aes_key

logger = logging.getLogger(__name__)

STALE_TOKEN_ERRCODE = -14
COOLDOWN_SECONDS = 3600
DEFAULT_BOT_TYPE = "3"
DEFAULT_LONG_POLL_TIMEOUT_MS = 35_000
DEFAULT_API_TIMEOUT_SEC = 15.0
DEFAULT_CONFIG_TIMEOUT_SEC = 10.0
DEFAULT_MEDIA_TIMEOUT_SEC = 60.0
MAX_QR_REFRESH_COUNT = 3
UPLOAD_MAX_RETRIES = 3

# Protocol enums matching src/api/types.ts
MESSAGE_TYPE_USER = 1
MESSAGE_TYPE_BOT = 2

ITEM_TYPE_TEXT = 1
ITEM_TYPE_IMAGE = 2
ITEM_TYPE_VOICE = 3
ITEM_TYPE_FILE = 4
ITEM_TYPE_VIDEO = 5

MESSAGE_STATE_NEW = 0
MESSAGE_STATE_GENERATING = 1
MESSAGE_STATE_FINISH = 2

UPLOAD_MEDIA_IMAGE = 1
UPLOAD_MEDIA_VIDEO = 2
UPLOAD_MEDIA_FILE = 3
UPLOAD_MEDIA_VOICE = 4

TYPING_STATUS_TYPING = 1
TYPING_STATUS_CANCEL = 2

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".avi"}
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ILinkError(Exception):
    """Base iLink protocol exception."""


class ILinkApiError(ILinkError):
    """Non-zero ret / errcode returned by iLink API."""

    def __init__(self, message: str, ret: int | None = None, errcode: int | None = None, errmsg: str = "") -> None:
        super().__init__(message)
        self.ret = ret
        self.errcode = errcode
        self.errmsg = errmsg


class StaleTokenError(ILinkApiError):
    """Raised when iLink returns ret=-14 or errcode=-14 (session/token stale)."""


class QrLoginError(ILinkError):
    """Raised when QR login fails or times out."""


@dataclass
class UploadedMedia:
    filekey: str
    download_param: str
    aeskey_hex: str
    raw_size: int
    ciphertext_size: int


@dataclass
class InboundMediaFile:
    item_type: int
    path: Path
    filename: str
    mime_hint: str = ""


@dataclass
class ExtractedMessage:
    dedup_key: str
    msg_id: str
    seq: int | None
    from_user_id: str
    to_user_id: str
    context_token: str | None
    create_time_ms: int | None
    text: str
    voice_texts: list[str] = field(default_factory=list)
    quote_texts: list[str] = field(default_factory=list)
    media_files: list[InboundMediaFile] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def combined_text(self) -> str:
        parts: list[str] = []
        if self.text.strip():
            parts.append(self.text.strip())
        for vt in self.voice_texts:
            if vt.strip() and vt.strip() != self.text.strip():
                parts.append(f"[语音转文字] {vt.strip()}")
        return "\n".join(parts).strip()


def random_wechat_uin() -> str:
    """X-WECHAT-UIN: random uint32 -> decimal ASCII string -> base64."""
    uint32 = int.from_bytes(os.urandom(4), "big")
    return base64.b64encode(str(uint32).encode("utf-8")).decode("ascii")


def build_base_info() -> dict[str, str]:
    return {
        "channel_version": CHANNEL_VERSION,
        "bot_agent": BOT_AGENT,
    }


def _append_cradle_hostname(url: str, route_tag: str | None) -> str:
    tag = (route_tag or "").strip()
    if not tag:
        return url
    cradle = tag if tag.startswith("g") else f"g{tag}"
    parsed = urlparse(url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    params["_cradle_hostname"] = cradle
    return urlunparse(parsed._replace(query=urlencode(params)))


def sanitize_filename(name: str | None, default_name: str = "attachment.bin") -> str:
    """Sanitize an untrusted inbound filename for safe local storage."""
    raw = (name or "").replace("\\", "/").split("/")[-1].strip()
    cleaned = _UNSAFE_FILENAME_RE.sub("_", raw).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = default_name
    if len(cleaned) > 120:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 12:
            cleaned = f"{stem[: 120 - len(ext) - 1]}.{ext}"
        else:
            cleaned = cleaned[:120]
    return cleaned


def detect_image_extension(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    return ".bin"


def chunk_text(text: str, limit: int = 2000) -> list[str]:
    """Split outbound text into clean chunks within WeChat message size limits."""
    clean = (text or "").strip()
    if not clean:
        return []
    if len(clean) <= limit:
        return [clean]

    chunks: list[str] = []
    remaining = clean
    while len(remaining) > limit:
        window = remaining[:limit]
        split_at = window.rfind("\n\n")
        if split_at < limit // 3:
            split_at = window.rfind("\n")
        if split_at < limit // 3:
            split_at = window.rfind(" ")
        if split_at < limit // 3:
            split_at = limit
        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def render_qr_terminal(qrcode_content: str) -> str:
    """Render an ASCII/Unicode QR code suitable for terminals."""
    import io

    qr = qrcode.QRCode(border=2)
    qr.add_data(qrcode_content)
    qr.make(fit=True)
    buf = io.StringIO()
    qr.print_ascii(out=buf, invert=True)
    return buf.getvalue()


def save_qr_png(qrcode_content: str, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img = qrcode.make(qrcode_content)
    img.save(str(output_path))
    return output_path


def _extract_ref_text(ref_msg: dict[str, Any] | None) -> str | None:
    if not isinstance(ref_msg, dict):
        return None
    parts: list[str] = []
    title = str(ref_msg.get("title") or "").strip()
    if title:
        parts.append(title)
    nested = ref_msg.get("message_item")
    if isinstance(nested, dict):
        t = nested.get("type")
        if t == ITEM_TYPE_TEXT and isinstance(nested.get("text_item"), dict):
            nt = str(nested["text_item"].get("text") or "").strip()
            if nt:
                parts.append(nt)
        elif t == ITEM_TYPE_VOICE and isinstance(nested.get("voice_item"), dict):
            vt = str(nested["voice_item"].get("text") or "").strip()
            parts.append(vt or "[语音]")
        elif t == ITEM_TYPE_IMAGE:
            parts.append("[图片]")
        elif t == ITEM_TYPE_FILE and isinstance(nested.get("file_item"), dict):
            fn = str(nested["file_item"].get("file_name") or "").strip()
            parts.append(f"[文件: {fn}]" if fn else "[文件]")
        elif t == ITEM_TYPE_VIDEO:
            parts.append("[视频]")
    if not parts:
        svr_id = str(ref_msg.get("svr_id") or "").strip()
        if svr_id:
            return f"[引用消息 ID: {svr_id}]"
        return None
    return " | ".join(parts)


class ILinkClient:
    """Client for Tencent's iLink Bot / ClawBot HTTP protocol."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        cdn_base_url: str = DEFAULT_CDN_BASE_URL,
        token: str | None = None,
        route_tag: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.cdn_base_url = (cdn_base_url or DEFAULT_CDN_BASE_URL).rstrip("/")
        self.token = token
        self.route_tag = route_tag
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(follow_redirects=True)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ILinkClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _common_headers(self) -> dict[str, str]:
        headers = {
            "iLink-App-Id": ILINK_APP_ID,
            "iLink-App-ClientVersion": str(ILINK_CLIENT_VERSION),
        }
        if self.route_tag:
            headers["SKRouteTag"] = self.route_tag
        return headers

    def _post_headers(self, include_auth: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": random_wechat_uin(),
            **self._common_headers(),
        }
        if include_auth and self.token and self.token.strip():
            headers["Authorization"] = f"Bearer {self.token.strip()}"
        return headers

    def _url(self, endpoint: str, base_override: str | None = None) -> str:
        base = (base_override or self.base_url).rstrip("/")
        ep = endpoint.lstrip("/")
        return _append_cradle_hostname(f"{base}/{ep}", self.route_tag)

    def _post_json(
        self,
        endpoint: str,
        payload: dict[str, Any],
        timeout: float,
        *,
        include_auth: bool = True,
        base_override: str | None = None,
    ) -> dict[str, Any]:
        url = self._url(endpoint, base_override=base_override)
        resp = self._client.post(
            url,
            headers=self._post_headers(include_auth=include_auth),
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
        if not resp.text.strip():
            raise ILinkError(f"Empty JSON body from {endpoint} (HTTP {resp.status_code})")
        return resp.json()

    def _get_json(
        self,
        endpoint: str,
        timeout: float,
        *,
        base_override: str | None = None,
    ) -> dict[str, Any]:
        url = self._url(endpoint, base_override=base_override)
        resp = self._client.get(
            url,
            headers=self._common_headers(),
            timeout=timeout,
        )
        resp.raise_for_status()
        if not resp.text.strip():
            raise ILinkError(f"Empty JSON body from {endpoint} (HTTP {resp.status_code})")
        return resp.json()

    # ------------------------------------------------------------------
    # QR Login
    # ------------------------------------------------------------------

    def get_bot_qrcode(
        self,
        bot_type: str = DEFAULT_BOT_TYPE,
        local_token_list: list[str] | None = None,
        bot_spam_ticket: str | None = None,
    ) -> dict[str, Any]:
        """POST /ilink/bot/get_bot_qrcode?bot_type=3 (no Authorization / no base_info)."""
        body: dict[str, Any] = {"local_token_list": list(local_token_list or [])}
        if bot_spam_ticket:
            body["bot_spam_ticket"] = bot_spam_ticket
        return self._post_json(
            f"ilink/bot/get_bot_qrcode?bot_type={quote(bot_type, safe='')}",
            body,
            timeout=DEFAULT_API_TIMEOUT_SEC,
            include_auth=False,
            base_override=DEFAULT_BASE_URL,
        )

    def get_qrcode_status(
        self,
        qrcode_val: str,
        *,
        base_url: str | None = None,
        verify_code: str | None = None,
        timeout_sec: float = 35.0,
    ) -> dict[str, Any]:
        """GET /ilink/bot/get_qrcode_status?qrcode=... (timeout/network error -> status='wait')."""
        endpoint = f"ilink/bot/get_qrcode_status?qrcode={quote(qrcode_val, safe='')}"
        if verify_code:
            endpoint += f"&verify_code={quote(verify_code, safe='')}"
        try:
            return self._get_json(
                endpoint,
                timeout=timeout_sec,
                base_override=base_url or DEFAULT_BASE_URL,
            )
        except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
            logger.debug("get_qrcode_status transient error treated as wait: %s", exc)
            return {"status": "wait"}

    def login_with_qr(
        self,
        *,
        bot_type: str = DEFAULT_BOT_TYPE,
        timeout_sec: float = 480.0,
        on_qr: Callable[[str, str], None] | None = None,
        read_verify_code: Callable[[str], str] | None = None,
        on_status: Callable[[str], None] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> AccountCredentials:
        """Execute full iLink QR code login flow and return AccountCredentials."""
        qr_data = self.get_bot_qrcode(bot_type=bot_type)
        qr_token = str(qr_data.get("qrcode") or "")
        qr_content = str(qr_data.get("qrcode_img_content") or "")
        if not qr_token or not qr_content:
            raise QrLoginError(f"get_bot_qrcode returned invalid payload: {qr_data}")

        if on_qr:
            on_qr(qr_content, qr_token)

        deadline = time.monotonic() + timeout_sec
        current_base = DEFAULT_BASE_URL
        refresh_count = 1
        pending_verify_code: str | None = None
        last_status = ""

        while time.monotonic() < deadline:
            resp = self.get_qrcode_status(
                qr_token,
                base_url=current_base,
                verify_code=pending_verify_code,
            )
            status = str(resp.get("status") or "wait")
            if status != last_status:
                last_status = status
                if on_status:
                    on_status(status)

            if "need_verifycode" in status:
                if not read_verify_code:
                    raise QrLoginError("PIN verification required by WeChat, but no input handler was provided.")
                prompt = (
                    "❌ 数字不匹配，请重新输入手机微信显示的数字："
                    if pending_verify_code
                    else "请输入手机微信显示的数字："
                )
                pending_verify_code = read_verify_code(prompt).strip()
                continue

            if status == "wait":
                sleep_fn(1.0)
                continue

            if status == "scaned":
                pending_verify_code = None
                sleep_fn(1.0)
                continue

            if status == "scaned_but_redirect":
                redirect_host = str(resp.get("redirect_host") or "").strip()
                if redirect_host:
                    current_base = f"https://{redirect_host}"
                sleep_fn(1.0)
                continue

            if status in ("expired", "verify_code_blocked"):
                pending_verify_code = None
                refresh_count += 1
                if refresh_count > MAX_QR_REFRESH_COUNT:
                    raise QrLoginError(f"QR login stopped after {MAX_QR_REFRESH_COUNT} refreshes ({status})")
                qr_data = self.get_bot_qrcode(bot_type=bot_type)
                qr_token = str(qr_data.get("qrcode") or "")
                qr_content = str(qr_data.get("qrcode_img_content") or "")
                if not qr_token or not qr_content:
                    raise QrLoginError(f"Failed to refresh QR code: {qr_data}")
                if on_qr:
                    on_qr(qr_content, qr_token)
                sleep_fn(1.0)
                continue

            if status == "binded_redirect":
                raise QrLoginError("Bot is already bound (binded_redirect); no new credentials issued.")

            if status == "confirmed":
                bot_token = str(resp.get("bot_token") or "").strip()
                ilink_bot_id = str(resp.get("ilink_bot_id") or "").strip()
                ilink_user_id = str(resp.get("ilink_user_id") or "").strip()
                baseurl = str(resp.get("baseurl") or current_base or DEFAULT_BASE_URL).strip().rstrip("/")
                if not bot_token or not ilink_bot_id:
                    raise QrLoginError(f"Confirmed login missing bot_token or ilink_bot_id: {resp}")
                return AccountCredentials(
                    bot_token=bot_token,
                    ilink_bot_id=ilink_bot_id,
                    ilink_user_id=ilink_user_id,
                    base_url=baseurl,
                    cdn_base_url=self.cdn_base_url,
                )

            sleep_fn(1.0)

        raise QrLoginError("QR login timed out waiting for confirmation.")

    # ------------------------------------------------------------------
    # Bot API
    # ------------------------------------------------------------------

    def get_updates(
        self,
        get_updates_buf: str = "",
        timeout_ms: int = DEFAULT_LONG_POLL_TIMEOUT_MS,
    ) -> dict[str, Any]:
        """POST /ilink/bot/getupdates long-poll."""
        timeout_sec = max(5.0, timeout_ms / 1000.0 + 2.0)
        try:
            resp = self._post_json(
                "ilink/bot/getupdates",
                {
                    "get_updates_buf": get_updates_buf or "",
                    "base_info": build_base_info(),
                },
                timeout=timeout_sec,
            )
        except httpx.TimeoutException:
            return {"ret": 0, "msgs": [], "get_updates_buf": get_updates_buf}

        ret = resp.get("ret")
        errcode = resp.get("errcode")
        errmsg = str(resp.get("errmsg") or "")
        if ret == STALE_TOKEN_ERRCODE or errcode == STALE_TOKEN_ERRCODE:
            raise StaleTokenError(
                f"getupdates returned stale token code -14 (ret={ret}, errcode={errcode}, errmsg={errmsg})",
                ret=ret,
                errcode=errcode,
                errmsg=errmsg,
            )
        if (ret is not None and ret != 0) or (errcode is not None and errcode != 0):
            raise ILinkApiError(
                f"getupdates failed (ret={ret}, errcode={errcode}, errmsg={errmsg})",
                ret=ret,
                errcode=errcode,
                errmsg=errmsg,
            )
        return resp

    def send_message(
        self,
        to_user_id: str,
        item_list: list[dict[str, Any]],
        *,
        context_token: str | None = None,
        client_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """POST /ilink/bot/sendmessage."""
        msg: dict[str, Any] = {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id or f"wob-{secrets.token_hex(8)}",
            "message_type": MESSAGE_TYPE_BOT,
            "message_state": MESSAGE_STATE_FINISH,
            "item_list": item_list,
        }
        if context_token:
            msg["context_token"] = context_token
        if run_id:
            msg["run_id"] = run_id

        resp = self._post_json(
            "ilink/bot/sendmessage",
            {
                "msg": msg,
                "base_info": build_base_info(),
            },
            timeout=DEFAULT_API_TIMEOUT_SEC,
        )
        ret = resp.get("ret")
        if ret is not None and ret != 0:
            raise ILinkApiError(
                f"sendmessage failed (ret={ret}, errmsg={resp.get('errmsg', '')})",
                ret=ret,
                errmsg=str(resp.get("errmsg") or ""),
            )
        return resp

    def send_text(
        self,
        to_user_id: str,
        text: str,
        *,
        context_token: str | None = None,
        chunk_limit: int = 2000,
    ) -> list[dict[str, Any]]:
        """Send text to WeChat, automatically chunking long messages."""
        chunks = chunk_text(text, limit=chunk_limit)
        if not chunks:
            return []
        responses: list[dict[str, Any]] = []
        for chunk in chunks:
            resp = self.send_message(
                to_user_id=to_user_id,
                item_list=[{"type": ITEM_TYPE_TEXT, "text_item": {"text": chunk}}],
                context_token=context_token,
            )
            responses.append(resp)
        return responses

    def get_config(self, ilink_user_id: str, context_token: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "ilink_user_id": ilink_user_id,
            "base_info": build_base_info(),
        }
        if context_token:
            body["context_token"] = context_token
        return self._post_json("ilink/bot/getconfig", body, timeout=DEFAULT_CONFIG_TIMEOUT_SEC)

    def send_typing(
        self,
        ilink_user_id: str,
        typing_ticket: str,
        status: int = TYPING_STATUS_TYPING,
    ) -> None:
        self._post_json(
            "ilink/bot/sendtyping",
            {
                "ilink_user_id": ilink_user_id,
                "typing_ticket": typing_ticket,
                "status": status,
                "base_info": build_base_info(),
            },
            timeout=DEFAULT_CONFIG_TIMEOUT_SEC,
        )

    def notify_start(self) -> dict[str, Any] | None:
        try:
            return self._post_json(
                "ilink/bot/msg/notifystart",
                {"base_info": build_base_info()},
                timeout=DEFAULT_CONFIG_TIMEOUT_SEC,
            )
        except Exception as exc:
            logger.warning("notify_start failed (non-fatal): %s", exc)
            return None

    def notify_stop(self) -> dict[str, Any] | None:
        try:
            return self._post_json(
                "ilink/bot/msg/notifystop",
                {"base_info": build_base_info()},
                timeout=DEFAULT_CONFIG_TIMEOUT_SEC,
            )
        except Exception as exc:
            logger.warning("notify_stop failed (non-fatal): %s", exc)
            return None

    # ------------------------------------------------------------------
    # Media Upload & Download (CDN + AES-128-ECB)
    # ------------------------------------------------------------------

    def get_upload_url(
        self,
        *,
        filekey: str,
        media_type: int,
        to_user_id: str,
        rawsize: int,
        rawfilemd5: str,
        filesize: int,
        aeskey_hex: str,
    ) -> dict[str, Any]:
        return self._post_json(
            "ilink/bot/getuploadurl",
            {
                "filekey": filekey,
                "media_type": media_type,
                "to_user_id": to_user_id,
                "rawsize": rawsize,
                "rawfilemd5": rawfilemd5,
                "filesize": filesize,
                "no_need_thumb": True,
                "aeskey": aeskey_hex,
                "base_info": build_base_info(),
            },
            timeout=DEFAULT_API_TIMEOUT_SEC,
        )

    def upload_file_to_cdn(self, file_path: Path, to_user_id: str, media_type: int | None = None) -> UploadedMedia:
        """Read, AES-128-ECB encrypt, and upload a local file to Tencent CDN."""
        path = Path(file_path)
        plaintext = path.read_bytes()
        raw_size = len(plaintext)
        raw_md5 = hashlib.md5(plaintext).hexdigest()
        ciphertext_size = aes_ecb_padded_size(raw_size)
        filekey = os.urandom(16).hex()
        aeskey = os.urandom(16)
        aeskey_hex = aeskey.hex()

        if media_type is None:
            ext = path.suffix.lower()
            if ext in _IMAGE_EXTS:
                media_type = UPLOAD_MEDIA_IMAGE
            elif ext in _VIDEO_EXTS:
                media_type = UPLOAD_MEDIA_VIDEO
            else:
                media_type = UPLOAD_MEDIA_FILE

        upload_resp = self.get_upload_url(
            filekey=filekey,
            media_type=media_type,
            to_user_id=to_user_id,
            rawsize=raw_size,
            rawfilemd5=raw_md5,
            filesize=ciphertext_size,
            aeskey_hex=aeskey_hex,
        )
        upload_full_url = str(upload_resp.get("upload_full_url") or "").strip()
        upload_param = str(upload_resp.get("upload_param") or "").strip()
        if upload_full_url:
            cdn_url = upload_full_url
        elif upload_param:
            cdn_url = (
                f"{self.cdn_base_url}/upload"
                f"?encrypted_query_param={quote(upload_param, safe='')}"
                f"&filekey={quote(filekey, safe='')}"
            )
        else:
            raise ILinkError(f"getuploadurl returned neither upload_full_url nor upload_param: {upload_resp}")

        ciphertext = aes_ecb_encrypt(plaintext, aeskey)
        last_err: Exception | None = None
        for attempt in range(1, UPLOAD_MAX_RETRIES + 1):
            try:
                resp = self._client.post(
                    cdn_url,
                    headers={"Content-Type": "application/octet-stream"},
                    content=ciphertext,
                    timeout=DEFAULT_MEDIA_TIMEOUT_SEC,
                )
                if 400 <= resp.status_code < 500:
                    err_msg = resp.headers.get("x-error-message") or resp.text
                    raise ILinkError(f"CDN upload client error {resp.status_code}: {err_msg}")
                if resp.status_code != 200:
                    err_msg = resp.headers.get("x-error-message") or f"HTTP {resp.status_code}"
                    raise ILinkError(f"CDN upload server error: {err_msg}")
                download_param = resp.headers.get("x-encrypted-param")
                if not download_param:
                    raise ILinkError("CDN upload response missing x-encrypted-param header")
                return UploadedMedia(
                    filekey=filekey,
                    download_param=download_param,
                    aeskey_hex=aeskey_hex,
                    raw_size=raw_size,
                    ciphertext_size=ciphertext_size,
                )
            except ILinkError as exc:
                last_err = exc
                if "client error" in str(exc):
                    raise
                logger.warning("CDN upload attempt %d/%d failed: %s", attempt, UPLOAD_MAX_RETRIES, exc)
            except Exception as exc:
                last_err = exc
                logger.warning("CDN upload attempt %d/%d error: %s", attempt, UPLOAD_MAX_RETRIES, exc)

        raise ILinkError(f"CDN upload failed after {UPLOAD_MAX_RETRIES} attempts: {last_err}")

    def send_file(
        self,
        to_user_id: str,
        file_path: Path,
        *,
        context_token: str | None = None,
        caption: str | None = None,
    ) -> list[dict[str, Any]]:
        """Upload a local image/video/file and send it via sendmessage."""
        path = Path(file_path)
        ext = path.suffix.lower()
        if ext in _IMAGE_EXTS:
            media_type = UPLOAD_MEDIA_IMAGE
        elif ext in _VIDEO_EXTS:
            media_type = UPLOAD_MEDIA_VIDEO
        else:
            media_type = UPLOAD_MEDIA_FILE

        uploaded = self.upload_file_to_cdn(path, to_user_id=to_user_id, media_type=media_type)
        # Match send.ts: Buffer.from(uploaded.aeskey, "utf8").toString("base64") -> base64(hex string)
        aes_key_b64 = base64.b64encode(uploaded.aeskey_hex.encode("ascii")).decode("ascii")
        cdn_ref = {
            "encrypt_query_param": uploaded.download_param,
            "aes_key": aes_key_b64,
            "encrypt_type": 1,
        }

        responses: list[dict[str, Any]] = []
        if caption and caption.strip():
            responses.extend(
                self.send_text(to_user_id, caption.strip(), context_token=context_token)
            )

        if media_type == UPLOAD_MEDIA_IMAGE:
            item = {
                "type": ITEM_TYPE_IMAGE,
                "image_item": {
                    "media": cdn_ref,
                    "mid_size": uploaded.ciphertext_size,
                },
            }
        elif media_type == UPLOAD_MEDIA_VIDEO:
            item = {
                "type": ITEM_TYPE_VIDEO,
                "video_item": {
                    "media": cdn_ref,
                    "video_size": uploaded.ciphertext_size,
                },
            }
        else:
            item = {
                "type": ITEM_TYPE_FILE,
                "file_item": {
                    "media": cdn_ref,
                    "file_name": path.name,
                    "len": str(uploaded.raw_size),
                },
            }

        responses.append(
            self.send_message(
                to_user_id=to_user_id,
                item_list=[item],
                context_token=context_token,
            )
        )
        return responses

    def _download_cdn_bytes(self, media: dict[str, Any]) -> bytes:
        full_url = str(media.get("full_url") or "").strip()
        enc_param = str(media.get("encrypt_query_param") or "").strip()
        if full_url:
            url = full_url
        elif enc_param:
            url = f"{self.cdn_base_url}/download?encrypted_query_param={quote(enc_param, safe='')}"
        else:
            raise ILinkError("CDNMedia has neither full_url nor encrypt_query_param")

        resp = self._client.get(url, timeout=DEFAULT_MEDIA_TIMEOUT_SEC)
        resp.raise_for_status()
        return resp.content

    def download_item_media(
        self,
        item: dict[str, Any],
        inbox_dir: Path,
        msg_id: str,
        date_str: str | None = None,
        index: int = 0,
    ) -> InboundMediaFile | None:
        """Download & decrypt an inbound media MessageItem to inbox_dir/<date>/<msg_id>_<filename>."""
        itype = item.get("type")
        day_dir = Path(inbox_dir) / (date_str or datetime.now().strftime("%Y-%m-%d"))
        day_dir.mkdir(parents=True, exist_ok=True)
        safe_msg_id = sanitize_filename(msg_id, default_name="msg")

        if itype == ITEM_TYPE_IMAGE:
            img = item.get("image_item") or {}
            media = img.get("media") or {}
            if not media.get("encrypt_query_param") and not media.get("full_url"):
                return None
            raw_bytes = self._download_cdn_bytes(media)
            hex_key = str(img.get("aeskey") or "").strip()
            media_b64_key = str(media.get("aes_key") or "").strip()
            if hex_key:
                key = bytes.fromhex(hex_key)
                data = aes_ecb_decrypt(raw_bytes, key)
            elif media_b64_key:
                key = parse_cdn_aes_key(media_b64_key)
                data = aes_ecb_decrypt(raw_bytes, key)
            else:
                data = raw_bytes
            ext = detect_image_extension(data)
            suffix = f"_{index}" if index > 0 else ""
            filename = f"image{suffix}{ext}"
            target = _unique_target(day_dir, f"{safe_msg_id}_{filename}")
            target.write_bytes(data)
            return InboundMediaFile(item_type=ITEM_TYPE_IMAGE, path=target, filename=filename, mime_hint="image/*")

        if itype == ITEM_TYPE_FILE:
            fitem = item.get("file_item") or {}
            media = fitem.get("media") or {}
            b64_key = str(media.get("aes_key") or "").strip()
            if (not media.get("encrypt_query_param") and not media.get("full_url")) or not b64_key:
                return None
            raw_bytes = self._download_cdn_bytes(media)
            data = aes_ecb_decrypt(raw_bytes, parse_cdn_aes_key(b64_key))
            filename = sanitize_filename(fitem.get("file_name"), default_name="file.bin")
            target = _unique_target(day_dir, f"{safe_msg_id}_{filename}")
            target.write_bytes(data)
            return InboundMediaFile(item_type=ITEM_TYPE_FILE, path=target, filename=filename)

        if itype == ITEM_TYPE_VIDEO:
            vitem = item.get("video_item") or {}
            media = vitem.get("media") or {}
            b64_key = str(media.get("aes_key") or "").strip()
            if (not media.get("encrypt_query_param") and not media.get("full_url")) or not b64_key:
                return None
            raw_bytes = self._download_cdn_bytes(media)
            data = aes_ecb_decrypt(raw_bytes, parse_cdn_aes_key(b64_key))
            suffix = f"_{index}" if index > 0 else ""
            filename = f"video{suffix}.mp4"
            target = _unique_target(day_dir, f"{safe_msg_id}_{filename}")
            target.write_bytes(data)
            return InboundMediaFile(item_type=ITEM_TYPE_VIDEO, path=target, filename=filename, mime_hint="video/mp4")

        if itype == ITEM_TYPE_VOICE:
            voice = item.get("voice_item") or {}
            media = voice.get("media") or {}
            b64_key = str(media.get("aes_key") or "").strip()
            if (not media.get("encrypt_query_param") and not media.get("full_url")) or not b64_key:
                return None
            raw_bytes = self._download_cdn_bytes(media)
            data = aes_ecb_decrypt(raw_bytes, parse_cdn_aes_key(b64_key))
            suffix = f"_{index}" if index > 0 else ""
            filename = f"voice{suffix}.silk"
            target = _unique_target(day_dir, f"{safe_msg_id}_{filename}")
            target.write_bytes(data)
            return InboundMediaFile(item_type=ITEM_TYPE_VOICE, path=target, filename=filename, mime_hint="audio/silk")

        return None

    def extract_inbound_message(
        self,
        msg: dict[str, Any],
        inbox_dir: Path,
        *,
        download_media: bool = True,
    ) -> ExtractedMessage:
        """Normalize a raw WeixinMessage from getupdates and download any attached media."""
        raw_msg_id = msg.get("message_id")
        msg_id = str(raw_msg_id).strip() if raw_msg_id is not None else ""
        seq = msg.get("seq")
        from_user_id = str(msg.get("from_user_id") or "").strip()
        to_user_id = str(msg.get("to_user_id") or "").strip()
        context_token = str(msg.get("context_token") or "").strip() or None
        create_time_ms = msg.get("create_time_ms")
        items = msg.get("item_list") or []

        if not msg_id:
            for item in items:
                if item.get("msg_id"):
                    msg_id = str(item["msg_id"]).strip()
                    break

        if msg_id:
            dedup_key = f"msg:{msg_id}"
        elif seq is not None:
            dedup_key = f"seq:{from_user_id}:{seq}"
        else:
            digest = hashlib.sha256(repr(msg).encode("utf-8")).hexdigest()[:16]
            dedup_key = f"hash:{from_user_id}:{digest}"
            msg_id = digest

        text_parts: list[str] = []
        voice_texts: list[str] = []
        quote_texts: list[str] = []
        media_files: list[InboundMediaFile] = []

        date_str: str | None = None
        if isinstance(create_time_ms, (int, float)) and create_time_ms > 0:
            date_str = datetime.fromtimestamp(create_time_ms / 1000.0).strftime("%Y-%m-%d")

        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            ref_text = _extract_ref_text(item.get("ref_msg"))
            if ref_text:
                quote_texts.append(ref_text)

            if itype == ITEM_TYPE_TEXT:
                t = str((item.get("text_item") or {}).get("text") or "")
                if t:
                    text_parts.append(t)
            elif itype == ITEM_TYPE_VOICE:
                vtext = str((item.get("voice_item") or {}).get("text") or "").strip()
                if vtext:
                    voice_texts.append(vtext)

            if download_media and itype in (ITEM_TYPE_IMAGE, ITEM_TYPE_FILE, ITEM_TYPE_VIDEO, ITEM_TYPE_VOICE):
                try:
                    saved = self.download_item_media(
                        item,
                        inbox_dir=inbox_dir,
                        msg_id=msg_id,
                        date_str=date_str,
                        index=idx,
                    )
                    if saved is not None:
                        media_files.append(saved)
                except Exception as exc:
                    logger.warning("Failed to download inbound media for msg=%s item=%d: %s", msg_id, idx, exc)

        return ExtractedMessage(
            dedup_key=dedup_key,
            msg_id=msg_id,
            seq=seq if isinstance(seq, int) else None,
            from_user_id=from_user_id,
            to_user_id=to_user_id,
            context_token=context_token,
            create_time_ms=int(create_time_ms) if isinstance(create_time_ms, (int, float)) else None,
            text="\n".join(text_parts),
            voice_texts=voice_texts,
            quote_texts=quote_texts,
            media_files=media_files,
            raw=msg,
        )


def _unique_target(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for i in range(1, 1000):
        alt = directory / f"{stem}_{i}{suffix}"
        if not alt.exists():
            return alt
    return directory / f"{stem}_{secrets.token_hex(4)}{suffix}"
