"""Feishu Open API client and self-built app bot long-connection transport.

REST calls follow the official docs:
  - Tenant access token: ``POST /open-apis/auth/v3/tenant_access_token/internal``
  - Bot info: ``GET /open-apis/bot/v3/info``
  - Send message: ``POST /open-apis/im/v1/messages?receive_id_type=...``
  - Reply message: ``POST /open-apis/im/v1/messages/{message_id}/reply``
  - List thread messages: ``GET /open-apis/im/v1/messages?container_id_type=thread&container_id=...``
  - Message resource download:
    ``GET /open-apis/im/v1/messages/{message_id}/resources/{file_key}?type=image|file``

The long connection uses the official ``lark-oapi`` SDK's endpoint discovery,
protobuf frame model, and ``EventDispatcherHandler``. The SDK's bundled
``lark.ws.Client`` owns a single module-global asyncio loop and therefore cannot
run two bots in one process; :class:`LarkWsTransport` keeps the same protocol
on a per-bot synchronous WebSocket so multiple bots run independently.
"""

from __future__ import annotations

import inspect
import json
import logging
import threading
import time
from typing import Any, Callable, Protocol
from urllib.parse import parse_qs, urlparse

import httpx

from .config import DEFAULT_FEISHU_BASE_URL, FeishuBotConfig, FeishuConfig
from .feishu_protocol import build_text_content

logger = logging.getLogger(__name__)

# Official Feishu error codes indicating an invalid/expired tenant access token.
TOKEN_INVALID_CODES = {99991661, 99991663, 99991664, 99991668, 99991671, 99991672}

# Official reply-message errors where the docs say to fall back to a non-thread reply:
# 230071 group does not support threaded replies; 230072 aggregated message cannot
# be replied to in a thread.
THREAD_REPLY_UNSUPPORTED_CODES = {230071, 230072}


class FeishuError(RuntimeError):
    """Base Feishu adapter exception."""


class FeishuConfigError(FeishuError):
    """Raised when a bot's App ID / App Secret configuration is incomplete."""


class FeishuApiError(FeishuError):
    """Raised when a Feishu Open API call fails."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


class FeishuWsError(FeishuError):
    """Raised when the long connection endpoint discovery or socket fails."""


# ---------------------------------------------------------------------------
# Open API client
# ---------------------------------------------------------------------------


def _response_json(resp: Any, *, context: str) -> dict[str, Any]:
    try:
        data = resp.json()
    except Exception as exc:
        snippet = (getattr(resp, "text", "") or "")[:200]
        raise FeishuApiError(
            f"Feishu {context} returned non-JSON response (status={resp.status_code}): {snippet}",
            http_status=resp.status_code,
        ) from exc
    if not isinstance(data, dict):
        raise FeishuApiError(
            f"Feishu {context} returned unexpected JSON payload",
            http_status=resp.status_code,
        )
    return data


class FeishuApiClient:
    """Thread-safe Feishu Open API client for one self-built app."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        base_url: str = DEFAULT_FEISHU_BASE_URL,
        http_client: httpx.Client | None = None,
        timeout_sec: float = 15.0,
        refresh_margin_sec: float = 60.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_url = (base_url or DEFAULT_FEISHU_BASE_URL).rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=timeout_sec)
        self._timeout = max(1.0, float(timeout_sec))
        self._refresh_margin = max(0.0, float(refresh_margin_sec))
        self._monotonic = monotonic_fn
        self._token_lock = threading.Lock()
        self._token = ""
        self._token_expires_at = 0.0

    def __repr__(self) -> str:
        return f"FeishuApiClient(app_id={self.app_id!r})"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def invalidate_token(self) -> None:
        with self._token_lock:
            self._token = ""
            self._token_expires_at = 0.0

    def get_tenant_access_token(self, *, force_refresh: bool = False) -> str:
        with self._token_lock:
            now = self._monotonic()
            if not force_refresh and self._token and now < self._token_expires_at:
                return self._token

            url = f"{self.base_url}/open-apis/auth/v3/tenant_access_token/internal"
            try:
                resp = self._client.post(
                    url,
                    json={"app_id": self.app_id, "app_secret": self.app_secret},
                    timeout=self._timeout,
                )
            except httpx.HTTPError as exc:
                raise FeishuApiError(
                    f"Feishu tenant_access_token request failed: {exc}"
                ) from exc

            payload = _response_json(resp, context="tenant_access_token")
            code = payload.get("code")
            try:
                code_int = int(code) if code is not None else None
            except (TypeError, ValueError):
                code_int = None
            if resp.status_code >= 400 or (code_int is not None and code_int != 0):
                raise FeishuApiError(
                    f"Feishu tenant_access_token failed (status={resp.status_code}, "
                    f"code={code}, msg={payload.get('msg')})",
                    code=code_int,
                    http_status=resp.status_code,
                )
            token = str(payload.get("tenant_access_token") or "").strip()
            if not token:
                raise FeishuApiError("Feishu tenant_access_token response missing token")
            try:
                expire = int(payload.get("expire", 7200))
            except (TypeError, ValueError):
                expire = 7200
            if expire <= 0:
                ttl = 0.0
            else:
                margin = min(self._refresh_margin, expire / 2.0)
                ttl = max(0.0, float(expire) - margin)
            self._token = token
            self._token_expires_at = now + ttl
            return token

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        context: str = "request",
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        for attempt in range(2):
            token = self.get_tenant_access_token(force_refresh=attempt > 0)
            headers = {"Authorization": f"Bearer {token}"}
            try:
                resp = self._client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=self._timeout,
                )
            except httpx.HTTPError as exc:
                raise FeishuApiError(f"Feishu {context} request failed: {exc}") from exc

            payload = _response_json(resp, context=context)
            code = payload.get("code")
            try:
                code_int = int(code) if code is not None else None
            except (TypeError, ValueError):
                code_int = None
            if (resp.status_code == 401 or code_int in TOKEN_INVALID_CODES) and attempt == 0:
                self.invalidate_token()
                continue
            if resp.status_code >= 400 or (code_int is not None and code_int != 0):
                raise FeishuApiError(
                    f"Feishu {context} failed (status={resp.status_code}, "
                    f"code={code}, msg={payload.get('msg')})",
                    code=code_int,
                    http_status=resp.status_code,
                )
            return payload
        raise FeishuApiError(f"Feishu {context} failed after token refresh")

    def get_bot_info(self) -> dict[str, Any]:
        payload = self._request("GET", "/open-apis/bot/v3/info", context="bot info")
        bot = payload.get("bot")
        if isinstance(bot, dict):
            return bot
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("bot"), dict):
            return data["bot"]
        return {}

    def send_message(
        self,
        *,
        receive_id: str,
        receive_id_type: str = "chat_id",
        msg_type: str = "text",
        content: str | dict[str, Any],
        uuid: str | None = None,
    ) -> dict[str, Any]:
        target = (receive_id or "").strip()
        if not target:
            raise ValueError("receive_id is required")
        id_type = str(receive_id_type or "").strip()
        if not id_type:
            raise ValueError("receive_id_type is required")
        content_str = (
            content
            if isinstance(content, str)
            else json.dumps(content, ensure_ascii=False)
        )
        body: dict[str, Any] = {
            "receive_id": target,
            "msg_type": msg_type,
            "content": content_str,
        }
        if uuid:
            body["uuid"] = str(uuid)[:50]
        payload = self._request(
            "POST",
            "/open-apis/im/v1/messages",
            params={"receive_id_type": id_type},
            json_body=body,
            context="send message",
        )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def send_text(
        self,
        *,
        receive_id: str,
        receive_id_type: str = "chat_id",
        text: str,
        chunk_limit: int = 2000,
        uuid_prefix: str | None = None,
    ) -> list[dict[str, Any]]:
        from .ilink_client import chunk_text

        chunks = chunk_text(text or "", limit=max(1, int(chunk_limit)))
        if not chunks:
            chunks = [""]
        results: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            uuid = f"{uuid_prefix}-{idx}"[:50] if uuid_prefix else None
            results.append(
                self.send_message(
                    receive_id=receive_id,
                    receive_id_type=receive_id_type,
                    msg_type="text",
                    content=build_text_content(chunk),
                    uuid=uuid,
                )
            )
        return results

    def reply_message(
        self,
        *,
        message_id: str,
        msg_type: str = "text",
        content: str | dict[str, Any],
        reply_in_thread: bool = False,
        uuid: str | None = None,
    ) -> dict[str, Any]:
        """Reply to ``message_id`` via the official reply-message endpoint.

        ``POST /open-apis/im/v1/messages/:message_id/reply`` with body
        ``msg_type``, ``content``, optional ``reply_in_thread`` and ``uuid``.
        """
        mid = (message_id or "").strip()
        if not mid:
            raise ValueError("message_id is required")
        content_str = (
            content
            if isinstance(content, str)
            else json.dumps(content, ensure_ascii=False)
        )
        body: dict[str, Any] = {
            "msg_type": msg_type,
            "content": content_str,
            "reply_in_thread": bool(reply_in_thread),
        }
        if uuid:
            body["uuid"] = str(uuid)[:50]
        payload = self._request(
            "POST",
            f"/open-apis/im/v1/messages/{mid}/reply",
            json_body=body,
            context="reply message",
        )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def reply_text(
        self,
        *,
        message_id: str,
        text: str,
        chunk_limit: int = 2000,
        reply_in_thread: bool = False,
        uuid_prefix: str | None = None,
    ) -> list[dict[str, Any]]:
        """Reply with text, splitting long text into same-thread reply chunks."""
        from .ilink_client import chunk_text

        chunks = chunk_text(text or "", limit=max(1, int(chunk_limit)))
        if not chunks:
            chunks = [""]
        results: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            uuid = f"{uuid_prefix}-{idx}"[:50] if uuid_prefix else None
            results.append(
                self.reply_message(
                    message_id=message_id,
                    msg_type="text",
                    content=build_text_content(chunk),
                    reply_in_thread=reply_in_thread,
                    uuid=uuid,
                )
            )
        return results

    def get_thread_root_message_id(self, thread_id: str) -> str:
        """Return the root message_id of a thread, or ``""`` when unavailable.

        Uses ``GET /open-apis/im/v1/messages`` with
        ``container_id_type=thread`` and oldest-first ordering (first item).
        """
        tid = (thread_id or "").strip()
        if not tid:
            return ""
        payload = self._request(
            "GET",
            "/open-apis/im/v1/messages",
            params={
                "container_id_type": "thread",
                "container_id": tid,
                "sort_type": "ByCreateTimeAsc",
                "page_size": 1,
            },
            context="list thread messages",
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            return ""
        items = data.get("items")
        if not isinstance(items, list):
            return ""
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("message_id") or "").strip()
            if mid:
                return mid
        return ""

    def download_message_resource(
        self,
        *,
        message_id: str,
        file_key: str,
        resource_type: str = "file",
    ) -> tuple[bytes, str]:
        mid = (message_id or "").strip()
        key = (file_key or "").strip()
        if not mid or not key:
            raise ValueError("message_id and file_key are required")
        url = f"{self.base_url}/open-apis/im/v1/messages/{mid}/resources/{key}"
        for attempt in range(2):
            token = self.get_tenant_access_token(force_refresh=attempt > 0)
            try:
                resp = self._client.get(
                    url,
                    params={"type": resource_type},
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=self._timeout,
                )
            except httpx.HTTPError as exc:
                raise FeishuApiError(f"Feishu resource download failed: {exc}") from exc

            content_type = resp.headers.get("content-type", "") or ""
            is_json = "application/json" in content_type.lower()
            if resp.status_code == 200 and not is_json:
                return resp.content, content_type

            payload: dict[str, Any] = {}
            if is_json or resp.status_code >= 400:
                try:
                    parsed = resp.json()
                    if isinstance(parsed, dict):
                        payload = parsed
                except Exception:
                    payload = {}
            code = payload.get("code")
            try:
                code_int = int(code) if code is not None else None
            except (TypeError, ValueError):
                code_int = None
            if (resp.status_code == 401 or code_int in TOKEN_INVALID_CODES) and attempt == 0:
                self.invalidate_token()
                continue
            if resp.status_code == 200 and code_int in (None, 0):
                return resp.content, content_type
            if resp.status_code >= 400 or code_int not in (None, 0):
                raise FeishuApiError(
                    f"Feishu resource download failed (status={resp.status_code}, "
                    f"code={code}, msg={payload.get('msg')})",
                    code=code_int,
                    http_status=resp.status_code,
                )
            return resp.content, content_type
        raise FeishuApiError("Feishu resource download failed after token refresh")


# ---------------------------------------------------------------------------
# Long-connection transport
# ---------------------------------------------------------------------------


class FeishuEventTransport(Protocol):
    def run(
        self,
        on_event: Callable[[dict[str, Any]], None],
        on_connected: Callable[[], None] | None = None,
    ) -> None: ...

    def close(self) -> None: ...


TransportFactory = Callable[[FeishuBotConfig, FeishuConfig], FeishuEventTransport]


def _ws_connect_kwargs() -> dict[str, Any]:
    from websockets.sync.client import connect

    params = inspect.signature(connect).parameters
    kwargs: dict[str, Any] = {}
    if "proxy" in params:
        # Keep the SDK's historical direct-connect behavior (websockets>=15
        # otherwise discovers environment proxies).
        kwargs["proxy"] = None
    return kwargs


def _frame_header(frame: Any, key: str) -> str:
    for header in frame.headers:
        if header.key == key:
            return str(header.value)
    return ""


class LarkWsTransport:
    """Per-bot Feishu long connection built on lark-oapi's official protocol types."""

    def __init__(
        self,
        bot: FeishuBotConfig,
        feishu_config: FeishuConfig,
        *,
        http_client: httpx.Client | None = None,
        connect_fn: Callable[[str, float], Any] | None = None,
    ) -> None:
        self.bot = bot
        self.config = feishu_config
        self._http_client = http_client
        self._connect_fn = connect_fn
        self._conn: Any | None = None
        self._conn_url = ""
        self._conn_id = ""
        self._service_id = ""
        self._stop_event = threading.Event()
        self._write_lock = threading.Lock()
        self._dispatcher: Any | None = None
        self._ping_interval = max(1.0, float(feishu_config.heartbeat_interval_sec))
        self._cache: dict[str, tuple[float, list[bytes | None]]] = {}
        self._cache_lock = threading.Lock()

    @property
    def connected(self) -> bool:
        return self._conn is not None and not self._stop_event.is_set()

    def close(self) -> None:
        self._stop_event.set()
        with self._write_lock:
            conn = self._conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _discover_endpoint(self) -> tuple[str, dict[str, Any]]:
        app_id = self.bot.resolve_app_id()
        secret = self.bot.resolve_app_secret()
        if not app_id:
            raise FeishuConfigError(f"Feishu bot '{self.bot.name}' is missing app_id (config or env)")
        if not secret:
            raise FeishuConfigError(
                f"Feishu bot '{self.bot.name}' is missing app_secret "
                f"(set {self.bot.secret_source()} or app_secret in config)"
            )
        url = f"{self.config.base_url.rstrip('/')}/callback/ws/endpoint"
        client = self._http_client
        owns = False
        if client is None:
            client = httpx.Client()
            owns = True
        try:
            try:
                resp = client.post(
                    url,
                    json={"AppID": app_id, "AppSecret": secret},
                    headers={"locale": "zh"},
                    timeout=self.config.connect_timeout_sec,
                )
            except httpx.HTTPError as exc:
                raise FeishuWsError(f"Feishu ws endpoint discovery failed: {exc}") from exc
        finally:
            if owns:
                client.close()

        try:
            payload = resp.json()
        except Exception as exc:
            raise FeishuWsError(
                f"Feishu ws endpoint discovery returned non-JSON (status={resp.status_code})"
            ) from exc
        if not isinstance(payload, dict):
            raise FeishuWsError("Feishu ws endpoint discovery returned unexpected payload")
        code = payload.get("code")
        try:
            code_int = int(code) if code is not None else None
        except (TypeError, ValueError):
            code_int = None
        if resp.status_code >= 400 or (code_int is not None and code_int != 0):
            raise FeishuWsError(
                f"Feishu ws endpoint discovery failed (status={resp.status_code}, "
                f"code={code}, msg={payload.get('msg')})"
            )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        conn_url = str(data.get("URL") or "").strip()
        if not conn_url:
            raise FeishuWsError("Feishu ws endpoint discovery returned empty URL")
        conf = data.get("ClientConfig") if isinstance(data.get("ClientConfig"), dict) else {}
        return conn_url, conf

    def _configure(self, conf: dict[str, Any]) -> None:
        ping = conf.get("PingInterval")
        if isinstance(ping, (int, float)) and ping > 0:
            self._ping_interval = float(ping)

    def _build_dispatcher(self, on_event: Callable[[dict[str, Any]], None]) -> Any:
        import lark_oapi as lark

        bot_name = self.bot.name

        def _handle(data: Any) -> None:
            try:
                marshaled = lark.JSON.marshal(data)
                payload = json.loads(marshaled) if isinstance(marshaled, str) else marshaled
                if isinstance(payload, dict):
                    on_event(payload)
            except Exception:
                logger.exception("Feishu bot '%s' event callback failed", bot_name)

        return (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(_handle)
            .build()
        )

    def _build_ping_frame(self) -> Any:
        from lark_oapi.ws.enum import FrameType, MessageType
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame

        frame = Frame()
        header = frame.headers.add()
        header.key = "type"
        header.value = MessageType.PING.value
        try:
            frame.service = int(self._service_id)
        except (TypeError, ValueError):
            frame.service = 0
        frame.method = FrameType.CONTROL.value
        frame.SeqID = 0
        frame.LogID = 0
        return frame

    def _send_bytes(self, data: bytes) -> None:
        with self._write_lock:
            conn = self._conn
            if conn is None:
                raise FeishuWsError("Feishu ws connection is closed")
            conn.send(data)

    def _send_frame(self, frame: Any) -> None:
        self._send_bytes(frame.SerializeToString())

    def _handle_control_frame(self, frame: Any) -> None:
        from lark_oapi.ws.enum import MessageType

        type_val = _frame_header(frame, "type")
        if type_val == MessageType.PING.value:
            return
        if type_val == MessageType.PONG.value:
            if not frame.payload:
                return
            try:
                conf = json.loads(frame.payload.decode("utf-8"))
                if isinstance(conf, dict):
                    if isinstance(conf.get("ClientConfig"), dict):
                        conf = conf["ClientConfig"]
                    self._configure(conf)
            except Exception:
                logger.debug("Feishu bot '%s' failed to parse pong config", self.bot.name)

    def _combine(self, msg_id: str, total: int, seq: int, payload: bytes) -> bytes | None:
        now = time.monotonic()
        with self._cache_lock:
            for key in [k for k, (ts, _buf) in self._cache.items() if now - ts > 5.0]:
                self._cache.pop(key, None)
            entry = self._cache.get(msg_id)
            if entry is None or len(entry[1]) != total:
                buf: list[bytes | None] = [None] * total
                self._cache[msg_id] = (now, buf)
            else:
                buf = entry[1]
            if 0 <= seq < total:
                buf[seq] = payload
            if any(part is None for part in buf):
                return None
            combined = b"".join(part for part in buf if part is not None)
            self._cache.pop(msg_id, None)
            return combined

    def _handle_data_frame(self, frame: Any) -> None:
        from lark_oapi.ws.enum import MessageType

        msg_id = _frame_header(frame, "message_id")
        type_val = _frame_header(frame, "type")
        sum_raw = _frame_header(frame, "sum") or "1"
        seq_raw = _frame_header(frame, "seq") or "0"
        payload = bytes(frame.payload)
        try:
            total = int(sum_raw)
        except (TypeError, ValueError):
            total = 1
        if total > 1:
            try:
                seq = int(seq_raw)
            except (TypeError, ValueError):
                seq = 0
            combined = self._combine(msg_id, total, seq, payload)
            if combined is None:
                return
            payload = combined
        if type_val != MessageType.EVENT.value:
            return

        code = 200
        start = time.monotonic()
        try:
            if self._dispatcher is not None:
                self._dispatcher._do_without_validation(payload)
        except Exception:
            logger.exception("Feishu bot '%s' failed to handle event payload", self.bot.name)
            code = 500
        elapsed_ms = int(round((time.monotonic() - start) * 1000))
        try:
            biz_rt = frame.headers.add()
            biz_rt.key = "biz_rt"
            biz_rt.value = str(elapsed_ms)
            frame.payload = json.dumps({"code": code}).encode("utf-8")
            self._send_frame(frame)
        except Exception as exc:
            logger.warning("Feishu bot '%s' failed to ack event frame: %s", self.bot.name, exc)

    def _handle_message(self, raw: bytes) -> None:
        from lark_oapi.ws.enum import FrameType
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame

        frame = Frame()
        frame.ParseFromString(raw)
        frame_type = FrameType(frame.method)
        if frame_type == FrameType.CONTROL:
            self._handle_control_frame(frame)
        elif frame_type == FrameType.DATA:
            self._handle_data_frame(frame)

    def run(
        self,
        on_event: Callable[[dict[str, Any]], None],
        on_connected: Callable[[], None] | None = None,
    ) -> None:
        if self._stop_event.is_set():
            return
        app_id = self.bot.resolve_app_id()
        secret = self.bot.resolve_app_secret()
        if not app_id:
            raise FeishuConfigError(f"Feishu bot '{self.bot.name}' is missing app_id (config or env)")
        if not secret:
            raise FeishuConfigError(
                f"Feishu bot '{self.bot.name}' is missing app_secret "
                f"(set {self.bot.secret_source()} or app_secret in config)"
            )

        self._dispatcher = self._build_dispatcher(on_event)
        conn_url, conf = self._discover_endpoint()
        self._configure(conf)
        parsed = urlparse(conn_url)
        query = parse_qs(parsed.query)
        self._conn_id = (query.get("device_id") or [""])[0]
        self._service_id = (query.get("service_id") or [""])[0] or str(
            conf.get("ServiceId") or ""
        )
        self._conn_url = conn_url

        connect_fn = self._connect_fn
        if connect_fn is None:
            from websockets.sync.client import connect as ws_connect

            ws_kwargs = _ws_connect_kwargs()

            def connect_fn(url: str, timeout: float) -> Any:
                return ws_connect(
                    url,
                    open_timeout=timeout,
                    close_timeout=2.0,
                    ping_interval=None,
                    max_size=8 * 1024 * 1024,
                    **ws_kwargs,
                )

        try:
            conn = connect_fn(conn_url, self.config.connect_timeout_sec)
        except Exception as exc:
            raise FeishuWsError(f"Feishu ws connect failed: {exc}") from exc
        with self._write_lock:
            self._conn = conn
        if on_connected is not None:
            try:
                on_connected()
            except Exception:
                logger.exception("Feishu bot '%s' on_connected callback failed", self.bot.name)
        logger.info(
            "Feishu bot '%s' long connection established (app_id=%s, ws=%s)",
            self.bot.name,
            app_id,
            conn_url,
        )

        recv_timeout = max(0.05, float(self.config.recv_timeout_sec))
        next_ping = time.monotonic() + self._ping_interval
        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                if now >= next_ping:
                    self._send_frame(self._build_ping_frame())
                    next_ping = now + self._ping_interval
                try:
                    raw = conn.recv(timeout=recv_timeout)
                except TimeoutError:
                    continue
                if raw is None:
                    continue
                if isinstance(raw, str):
                    raw = raw.encode("utf-8")
                self._handle_message(raw)
        except Exception as exc:
            if self._stop_event.is_set():
                return
            raise FeishuWsError(
                f"Feishu bot '{self.bot.name}' long connection closed: {exc}"
            ) from exc
        finally:
            with self._write_lock:
                if self._conn is conn:
                    self._conn = None
            try:
                conn.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Per-bot reconnect loop
# ---------------------------------------------------------------------------


class FeishuBotConnection:
    """Maintains one bot's long connection with reconnect backoff."""

    def __init__(
        self,
        bot: FeishuBotConfig,
        feishu_config: FeishuConfig,
        *,
        on_event: Callable[[dict[str, Any], "FeishuBotConnection"], None] | None = None,
        transport_factory: TransportFactory | None = None,
        wait_fn: Callable[[float], Any] | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.bot = bot
        self.config = feishu_config
        self._on_event = on_event
        self._transport_factory = transport_factory or (
            lambda b, c: LarkWsTransport(b, c)
        )
        self._wait_fn = wait_fn
        self._monotonic = monotonic_fn
        self._stop_event = threading.Event()
        self._connected = threading.Event()
        self._transport: FeishuEventTransport | None = None
        self._state_lock = threading.Lock()
        self._connected_generation = 0

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def stop(self) -> None:
        self._stop_event.set()
        with self._state_lock:
            transport = self._transport
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass

    def _wait(self, delay: float) -> None:
        if self._wait_fn is not None:
            self._wait_fn(delay)
        else:
            self._stop_event.wait(delay)

    def _mark_connected(self) -> None:
        with self._state_lock:
            self._connected_generation += 1
        self._connected.set()

    def _handle_event(self, payload: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(payload, self)
        except Exception:
            logger.exception("Feishu bot '%s' event handler failed", self.bot.name)

    def _run_session(self) -> None:
        app_id = self.bot.resolve_app_id()
        secret = self.bot.resolve_app_secret()
        if not app_id:
            raise FeishuConfigError(f"Feishu bot '{self.bot.name}' is missing app_id (config or env)")
        if not secret:
            raise FeishuConfigError(
                f"Feishu bot '{self.bot.name}' is missing app_secret "
                f"(set {self.bot.secret_source()} or app_secret in config)"
            )
        transport = self._transport_factory(self.bot, self.config)
        with self._state_lock:
            self._transport = transport
        try:
            transport.run(self._handle_event, on_connected=self._mark_connected)
        finally:
            self._connected.clear()
            with self._state_lock:
                if self._transport is transport:
                    self._transport = None

    def run_forever(self) -> None:
        """Run reconnect loop with exponential backoff until ``stop()`` is called."""
        attempt = 0
        while not self._stop_event.is_set():
            gen_before = self._connected_generation
            err: Exception | None = None
            try:
                self._run_session()
            except FeishuConfigError as exc:
                logger.error("Feishu bot '%s' configuration error: %s", self.bot.name, exc)
                return
            except Exception as exc:
                err = exc
            if self._stop_event.is_set():
                break
            if self._connected_generation != gen_before:
                attempt = 0
            attempt += 1
            delay = min(
                self.config.reconnect_max_delay_sec,
                self.config.reconnect_base_delay_sec * (2 ** (attempt - 1)),
            )
            logger.warning(
                "Feishu bot '%s' connection closed (%s); reconnecting in %.1fs (attempt %d)",
                self.bot.name,
                err or "connection ended",
                delay,
                attempt,
            )
            self._wait(delay)
