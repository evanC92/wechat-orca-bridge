"""WeCom intelligent-bot long-connection protocol codec and inbound message parsing.

Implements the JSON frames documented at:
  - https://developer.work.weixin.qq.com/document/path/101463 (long connection)
  - https://developer.work.weixin.qq.com/document/path/101842 (receive messages)

Message body structures for image/file/video/voice/mixed follow the shared
"receive message" schema. The official page is gated behind a WeCom admin
session, so the parsing below is intentionally tolerant of reasonable field
aliases and any uncertain points are called out in README.md.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .ilink_client import ExtractedMessage, InboundMediaFile, sanitize_filename

logger = logging.getLogger(__name__)

WECOM_WS_URL = "wss://openws.work.weixin.qq.com"

CMD_SUBSCRIBE = "aibot_subscribe"
CMD_PING = "ping"
CMD_MSG_CALLBACK = "aibot_msg_callback"
CMD_EVENT_CALLBACK = "aibot_event_callback"
CMD_RESPOND_MSG = "aibot_respond_msg"
CMD_RESPOND_WELCOME_MSG = "aibot_respond_welcome_msg"
CMD_RESPOND_UPDATE_MSG = "aibot_respond_update_msg"
CMD_SEND_MSG = "aibot_send_msg"

CHAT_TYPE_SINGLE = "single"
CHAT_TYPE_GROUP = "group"

_AT_TAIL_BOUNDARY = r"(?=[\s:：,，]|$)"
_LEADING_AT_RE = re.compile(r"^@([^\s:：,，]+)(?=[\s:：,，]|$)\s*")


def new_req_id() -> str:
    return uuid.uuid4().hex


def new_stream_id() -> str:
    return uuid.uuid4().hex


def parse_chat_type(value: Any) -> int | None:
    """Normalize chat type for ``aibot_send_msg``: single=1, group=2, unknown->None."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid chat_type: {value!r}")
    if isinstance(value, int):
        if value in (1, 2):
            return value
        raise ValueError(f"Invalid chat_type: {value!r} (expected 1=single or 2=group)")
    text = str(value).strip().lower()
    if text in {"1", "single", "single_chat", "user", "private", "direct"}:
        return 1
    if text in {"2", "group", "group_chat", "chat"}:
        return 2
    raise ValueError(f"Invalid chat_type: {value!r} (expected single/group or 1/2)")


def normalize_chat_type(value: Any) -> str:
    """Normalize callback ``body.chattype`` to 'single' or 'group'."""
    text = str(value or "").strip().lower()
    if text in {"group", "group_chat", "2"}:
        return CHAT_TYPE_GROUP
    if text in {"single", "single_chat", "1"}:
        return CHAT_TYPE_SINGLE
    return text or CHAT_TYPE_SINGLE


# ---------------------------------------------------------------------------
# Outbound frame builders
# ---------------------------------------------------------------------------


def build_subscribe_frame(bot_id: str, secret: str, *, req_id: str | None = None) -> dict[str, Any]:
    return {
        "cmd": CMD_SUBSCRIBE,
        "headers": {"req_id": req_id or new_req_id()},
        "body": {"bot_id": bot_id, "secret": secret},
    }


def build_ping_frame(*, req_id: str | None = None) -> dict[str, Any]:
    return {"cmd": CMD_PING, "headers": {"req_id": req_id or new_req_id()}}


def build_stream_reply_frame(
    req_id: str,
    content: str,
    *,
    stream_id: str | None = None,
    finish: bool = True,
) -> dict[str, Any]:
    return {
        "cmd": CMD_RESPOND_MSG,
        "headers": {"req_id": req_id},
        "body": {
            "msgtype": "stream",
            "stream": {
                "id": stream_id or new_stream_id(),
                "finish": bool(finish),
                "content": content,
            },
        },
    }


def build_stream_reply_frames(
    req_id: str,
    content: str,
    *,
    stream_id: str | None = None,
    finish: bool = True,
    chunk_limit: int = 2000,
) -> list[dict[str, Any]]:
    """Build one or more stream reply frames; the first reuses ``stream_id`` when given."""
    from .ilink_client import chunk_text

    limit = max(200, int(chunk_limit))
    chunks = chunk_text(content, limit=limit)
    if not chunks:
        chunks = [""]
    frames: list[dict[str, Any]] = []
    for idx, chunk in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        sid = stream_id if (idx == 0 and stream_id) else new_stream_id()
        frames.append(
            build_stream_reply_frame(
                req_id,
                chunk,
                stream_id=sid,
                finish=(finish if is_last else True),
            )
        )
    return frames


def build_welcome_frame(req_id: str, content: str) -> dict[str, Any]:
    return {
        "cmd": CMD_RESPOND_WELCOME_MSG,
        "headers": {"req_id": req_id},
        "body": {"msgtype": "text", "text": {"content": content}},
    }


def build_send_msg_frame(
    chatid: str,
    text: str,
    *,
    chat_type: int | str | None = None,
    req_id: str | None = None,
) -> dict[str, Any]:
    target = (chatid or "").strip()
    if not target:
        raise ValueError("chatid is required for aibot_send_msg")
    body: dict[str, Any] = {
        "chatid": target,
        "msgtype": "markdown",
        "markdown": {"content": text or ""},
    }
    parsed_type = parse_chat_type(chat_type)
    if parsed_type is not None:
        body["chat_type"] = parsed_type
    return {"cmd": CMD_SEND_MSG, "headers": {"req_id": req_id or new_req_id()}, "body": body}


def parse_frame(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    if isinstance(raw, str):
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    raise ValueError("WeCom frame must be a JSON object")


def frame_req_id(frame: dict[str, Any]) -> str:
    headers = frame.get("headers")
    if not isinstance(headers, dict):
        return ""
    return str(headers.get("req_id") or "").strip()


def frame_errcode(frame: dict[str, Any]) -> int | None:
    if "errcode" not in frame or frame.get("errcode") is None:
        return None
    try:
        return int(frame["errcode"])
    except (TypeError, ValueError):
        return -1


def is_command_response(frame: dict[str, Any]) -> bool:
    return "errcode" in frame or ("cmd" not in frame and "headers" in frame)


# ---------------------------------------------------------------------------
# @mention stripping
# ---------------------------------------------------------------------------


def strip_bot_mentions(
    text: str,
    *,
    mention_names: tuple[str, ...] | list[str] = (),
    preserve_at_names: tuple[str, ...] | list[str] = (),
    strip_leading_unmatched_at: bool = False,
) -> str:
    """Remove WeCom group-chat ``@机器人`` placeholder text.

    - Known bot display names (``mention_names``) are removed wherever they appear
      as an @mention.
    - In group chat, a leading ``@<token>`` that does not match a configured
      route/bot name (``preserve_at_names``) is treated as the bot placeholder and
      removed, matching the official example ``"@RobotA hello robot"``.
    """
    raw = (text or "").strip()
    if not raw:
        return ""

    names = [n.strip().lstrip("@") for n in mention_names if n and n.strip()]
    for name in sorted(set(names), key=len, reverse=True):
        pattern = re.compile(rf"@{re.escape(name)}{_AT_TAIL_BOUNDARY}", re.IGNORECASE)
        raw = pattern.sub(" ", raw)
    raw = re.sub(r"[ \t]{2,}", " ", raw).strip()

    if strip_leading_unmatched_at:
        preserved = {n.strip().lstrip("@").lower() for n in preserve_at_names if n and n.strip()}
        while True:
            m = _LEADING_AT_RE.match(raw)
            if not m:
                break
            token = m.group(1).strip()
            if token.lower() in preserved:
                break
            raw = raw[m.end() :].lstrip()
    return raw.strip()


# ---------------------------------------------------------------------------
# Inbound parsing
# ---------------------------------------------------------------------------


@dataclass
class WeComMediaDescriptor:
    kind: str  # "image" | "file" | "video"
    url: str = ""
    aeskey: str | None = None
    filename: str | None = None


@dataclass
class WeComInboundMessage:
    bot_name: str
    dedup_key: str
    msg_id: str
    req_id: str
    aibot_id: str
    chat_id: str
    chat_type: str
    from_user_id: str
    msg_type: str
    text: str
    voice_texts: list[str] = field(default_factory=list)
    media_files: list[InboundMediaFile] = field(default_factory=list)
    media_descriptors: list[WeComMediaDescriptor] = field(default_factory=list)
    media_errors: list[str] = field(default_factory=list)
    create_time_ms: int | None = None
    source: str | None = None
    raw_body: dict[str, Any] = field(default_factory=dict)
    extracted: ExtractedMessage | None = None

    @property
    def combined_text(self) -> str:
        parts: list[str] = []
        if self.text.strip():
            parts.append(self.text.strip())
        for vt in self.voice_texts:
            if vt.strip() and vt.strip() != self.text.strip():
                parts.append(f"[语音转文字] {vt.strip()}")
        return "\n".join(parts).strip()


@dataclass
class WeComEvent:
    bot_name: str
    event_type: str
    req_id: str
    msg_id: str
    aibot_id: str
    from_user_id: str
    chat_id: str
    chat_type: str
    create_time_ms: int | None
    raw_body: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


class MediaSaver(Protocol):
    def save_media(
        self,
        descriptor: WeComMediaDescriptor,
        *,
        msg_id: str,
        inbox_dir: Path,
        date_str: str | None = None,
        index: int = 0,
    ) -> InboundMediaFile: ...


def _extract_media_descriptor(kind: str, payload: Any) -> WeComMediaDescriptor | None:
    if not isinstance(payload, dict):
        return None
    url = str(payload.get("url") or payload.get("download_url") or "").strip()
    aeskey = payload.get("aeskey") or payload.get("aes_key")
    filename = payload.get("filename") or payload.get("file_name") or payload.get("name")
    if not url and not aeskey:
        return None
    return WeComMediaDescriptor(
        kind=kind,
        url=url,
        aeskey=str(aeskey).strip() if aeskey else None,
        filename=str(filename).strip() if filename else None,
    )


def _collect_body_content(
    body: dict[str, Any],
) -> tuple[str, list[str], list[WeComMediaDescriptor]]:
    msg_type = str(body.get("msgtype") or "").strip().lower()
    text_parts: list[str] = []
    voice_texts: list[str] = []
    media: list[WeComMediaDescriptor] = []

    def _consume_item(item: dict[str, Any]) -> None:
        itype = str(item.get("msgtype") or item.get("type") or "").strip().lower()
        if itype == "text":
            content = str((item.get("text") or {}).get("content") or "")
            if content:
                text_parts.append(content)
        elif itype == "voice":
            voice = item.get("voice") if isinstance(item.get("voice"), dict) else {}
            vtext = str(voice.get("content") or voice.get("text") or "").strip()
            if vtext:
                voice_texts.append(vtext)
        elif itype in ("image", "file", "video"):
            desc = _extract_media_descriptor(itype, item.get(itype))
            if desc is not None:
                media.append(desc)

    if msg_type == "text":
        content = str((body.get("text") or {}).get("content") or "")
        if content:
            text_parts.append(content)
    elif msg_type == "voice":
        voice = body.get("voice") if isinstance(body.get("voice"), dict) else {}
        vtext = str(voice.get("content") or voice.get("text") or "").strip()
        if vtext:
            voice_texts.append(vtext)
    elif msg_type in ("image", "file", "video"):
        desc = _extract_media_descriptor(msg_type, body.get(msg_type))
        if desc is not None:
            media.append(desc)
    elif msg_type == "mixed":
        mixed = body.get("mixed") if isinstance(body.get("mixed"), dict) else {}
        items = mixed.get("msg_item") or mixed.get("items") or body.get("msg_item") or []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    _consume_item(item)
    else:
        # Some callback payloads put the item payload flat alongside msgtype.
        for candidate in ("text", "voice", "image", "file", "video"):
            if candidate in body and isinstance(body.get(candidate), dict):
                _consume_item({"msgtype": candidate, candidate: body[candidate]})

    return "\n".join(text_parts), voice_texts, media


def _create_time_ms(raw: Any) -> int | None:
    if not isinstance(raw, (int, float)) or raw <= 0:
        return None
    value = int(raw)
    # Official callback examples use seconds (1700000000).
    if value < 10_000_000_000:
        return value * 1000
    return value


def parse_event_callback(frame: dict[str, Any], *, bot_name: str) -> WeComEvent:
    body = frame.get("body")
    if not isinstance(body, dict):
        body = {}
    event = body.get("event") if isinstance(body.get("event"), dict) else {}
    from_obj = body.get("from") if isinstance(body.get("from"), dict) else {}
    return WeComEvent(
        bot_name=bot_name,
        event_type=str(event.get("eventtype") or body.get("eventtype") or "").strip(),
        req_id=frame_req_id(frame),
        msg_id=str(body.get("msgid") or "").strip(),
        aibot_id=str(body.get("aibotid") or "").strip(),
        from_user_id=str(from_obj.get("userid") or "").strip(),
        chat_id=str(body.get("chatid") or "").strip(),
        chat_type=normalize_chat_type(body.get("chattype") or ("group" if body.get("chatid") else "single")),
        create_time_ms=_create_time_ms(body.get("create_time")),
        raw_body=body,
        raw=frame,
    )


def resolve_msg_id(body: dict[str, Any]) -> str:
    """Return body.msgid, or a stable digest fallback when the server omits it."""
    msg_id = str(body.get("msgid") or "").strip()
    if msg_id:
        return msg_id
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]


def parse_msg_callback(
    frame: dict[str, Any],
    *,
    bot_name: str,
    inbox_dir: Path | None = None,
    download_media: bool = True,
    media_saver: MediaSaver | None = None,
    mention_names: tuple[str, ...] | list[str] = (),
    preserve_at_names: tuple[str, ...] | list[str] = (),
    now: datetime | None = None,
) -> WeComInboundMessage:
    """Parse one ``aibot_msg_callback`` frame into a normalized inbound message."""
    body = frame.get("body")
    if not isinstance(body, dict):
        raise ValueError("aibot_msg_callback missing body object")

    msg_id = resolve_msg_id(body)
    dedup_key = f"wecom:{bot_name}:{msg_id}"

    from_obj = body.get("from") if isinstance(body.get("from"), dict) else {}
    from_user_id = str(from_obj.get("userid") or "").strip()
    chat_id = str(body.get("chatid") or "").strip()
    chat_type = normalize_chat_type(body.get("chattype") or ("group" if chat_id else "single"))
    msg_type = str(body.get("msgtype") or "").strip().lower()
    compat = body.get("compat_info") if isinstance(body.get("compat_info"), dict) else {}
    source = str(compat.get("source") or "").strip() or None
    create_time_ms = _create_time_ms(body.get("create_time"))

    raw_text, voice_texts, descriptors = _collect_body_content(body)
    text = strip_bot_mentions(
        raw_text,
        mention_names=mention_names,
        preserve_at_names=preserve_at_names,
        strip_leading_unmatched_at=(chat_type == CHAT_TYPE_GROUP),
    )

    media_files: list[InboundMediaFile] = []
    media_errors: list[str] = []
    date_str: str | None = None
    if create_time_ms:
        date_str = datetime.fromtimestamp(create_time_ms / 1000.0).strftime("%Y-%m-%d")
    elif now is not None:
        date_str = now.strftime("%Y-%m-%d")
    else:
        date_str = datetime.now().strftime("%Y-%m-%d")

    if download_media and media_saver is not None and inbox_dir is not None:
        for idx, desc in enumerate(descriptors):
            try:
                saved = media_saver.save_media(
                    desc,
                    msg_id=msg_id,
                    inbox_dir=inbox_dir,
                    date_str=date_str,
                    index=idx,
                )
                if saved is not None:
                    media_files.append(saved)
            except Exception as exc:
                logger.warning(
                    "WeCom inbound media download failed (bot=%s msg=%s kind=%s): %s",
                    bot_name,
                    msg_id,
                    desc.kind,
                    exc,
                )
                media_errors.append(f"{desc.kind}: {exc}")

    extracted = ExtractedMessage(
        dedup_key=dedup_key,
        msg_id=msg_id,
        seq=None,
        from_user_id=from_user_id,
        to_user_id=chat_id,
        context_token=None,
        create_time_ms=create_time_ms,
        text=text,
        voice_texts=voice_texts,
        quote_texts=[],
        media_files=media_files,
        raw=frame,
    )

    return WeComInboundMessage(
        bot_name=bot_name,
        dedup_key=dedup_key,
        msg_id=msg_id,
        req_id=frame_req_id(frame),
        aibot_id=str(body.get("aibotid") or "").strip(),
        chat_id=chat_id,
        chat_type=chat_type,
        from_user_id=from_user_id,
        msg_type=msg_type,
        text=text,
        voice_texts=voice_texts,
        media_files=media_files,
        media_descriptors=descriptors,
        media_errors=media_errors,
        create_time_ms=create_time_ms,
        source=source,
        raw_body=body,
        extracted=extracted,
    )
