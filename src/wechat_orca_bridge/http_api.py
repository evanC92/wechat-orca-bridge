"""Local loopback HTTP notify server for async/proactive push back to WeChat."""

from __future__ import annotations

import hmac
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .config import AccountCredentials, BridgeConfig
from .ilink_client import ILinkClient
from .state import StateStore

logger = logging.getLogger(__name__)


class NotifyDispatcher:
    """Thread-safe outbound WeChat sender backed by StateStore context tokens."""

    def __init__(
        self,
        account: AccountCredentials,
        config: BridgeConfig,
        state: StateStore,
        client_factory: Callable[[], ILinkClient] | None = None,
    ) -> None:
        self.account = account
        self.config = config
        self.state = state
        self._client_factory = client_factory or (
            lambda: ILinkClient(
                base_url=account.base_url,
                cdn_base_url=account.cdn_base_url,
                token=account.bot_token,
                route_tag=config.route_tag,
            )
        )
        self._lock = threading.Lock()

    def send(
        self,
        *,
        to_user_id: str | None = None,
        text: str = "",
        file_path: str | None = None,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        target = (to_user_id or "").strip()
        if not target:
            if len(self.config.allow_from) == 1:
                target = self.config.allow_from[0]
            else:
                raise ValueError("Missing 'to' user_id (and allow_from does not have a single default user)")

        if not self.config.is_user_allowed(target):
            raise PermissionError(f"Recipient '{target}' is not in allow_from")

        if not text.strip() and not file_path:
            raise ValueError("At least one of 'text' or 'file_path' must be provided")

        ctx = context_token
        if not ctx:
            cached = self.state.get_context_token(target)
            if cached:
                ctx = cached[0]

        with self._lock:
            client = self._client_factory()
            try:
                if file_path:
                    p = Path(file_path).expanduser()
                    if not p.is_file():
                        raise FileNotFoundError(f"File not found: {p}")
                    resps = client.send_file(
                        to_user_id=target,
                        file_path=p,
                        context_token=ctx,
                        caption=text.strip() or None,
                    )
                else:
                    resps = client.send_text(
                        to_user_id=target,
                        text=text,
                        context_token=ctx,
                        chunk_limit=self.config.poll.text_chunk_limit,
                    )
            finally:
                client.close()

        return {
            "ok": True,
            "to": target,
            "sent_count": len(resps),
            "used_context_token": bool(ctx),
        }


def make_http_handler(
    config: BridgeConfig,
    account: AccountCredentials | None,
    dispatcher: NotifyDispatcher | None,
    wecom_dispatcher: Any | None = None,
    feishu_dispatcher: Any | None = None,
) -> type[BaseHTTPRequestHandler]:
    expected_token = config.http_api.bearer_token

    class BridgeHttpHandler(BaseHTTPRequestHandler):
        server_version = "wechat-orca-bridge/0.1"

        def log_message(self, format: str, *args: object) -> None:
            logger.debug("http_api: " + format, *args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _is_authorized(self) -> bool:
            auth = self.headers.get("Authorization") or ""
            if not auth.startswith("Bearer "):
                return False
            supplied = auth[len("Bearer ") :].strip()
            return bool(expected_token) and hmac.compare_digest(supplied, expected_token)

        def _read_json_object(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                return None

            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                self._send_json(400, {"ok": False, "error": "invalid_json"})
                return None

            if not isinstance(data, dict):
                self._send_json(400, {"ok": False, "error": "json_body_must_be_object"})
                return None
            return data

        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] == "/health":
                health: dict[str, Any] = {
                    "ok": True,
                    "bot_id": account.ilink_bot_id if account else None,
                    "allow_from_count": len(config.allow_from),
                }
                if wecom_dispatcher is not None:
                    health["wecom_bots"] = list(getattr(wecom_dispatcher, "bot_names", []))
                    health["wecom_connected_bots"] = list(
                        getattr(wecom_dispatcher, "connected_bot_names", [])
                    )
                if feishu_dispatcher is not None:
                    health["feishu_bots"] = list(getattr(feishu_dispatcher, "bot_names", []))
                    health["feishu_connected_bots"] = list(
                        getattr(feishu_dispatcher, "connected_bot_names", [])
                    )
                self._send_json(200, health)
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path not in ("/send", "/wecom/send", "/feishu/send"):
                self._send_json(404, {"ok": False, "error": "not_found"})
                return

            if path == "/send" and dispatcher is None:
                self._send_json(503, {"ok": False, "error": "wechat_not_configured"})
                return
            if path == "/wecom/send" and wecom_dispatcher is None:
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            if path == "/feishu/send" and feishu_dispatcher is None:
                self._send_json(404, {"ok": False, "error": "not_found"})
                return

            if not self._is_authorized():
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return

            data = self._read_json_object()
            if data is None:
                return

            if path == "/wecom/send":
                if data.get("file_path") or data.get("file"):
                    self._send_json(
                        400,
                        {"ok": False, "error": "file_push_not_supported_for_wecom"},
                    )
                    return
                try:
                    result = wecom_dispatcher.send(
                        bot_name=data.get("bot") or data.get("bot_name"),
                        chatid=data.get("chatid")
                        or data.get("chat_id")
                        or data.get("to"),
                        chat_type=data.get("chat_type"),
                        text=str(data.get("text") or ""),
                    )
                    self._send_json(200, result)
                except LookupError as exc:
                    self._send_json(404, {"ok": False, "error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except RuntimeError as exc:
                    self._send_json(503, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    logger.exception("http_api /wecom/send failed")
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if path == "/feishu/send":
                if data.get("file_path") or data.get("file"):
                    self._send_json(
                        400,
                        {"ok": False, "error": "file_push_not_supported_for_feishu"},
                    )
                    return
                try:
                    result = feishu_dispatcher.send(
                        bot_name=data.get("bot") or data.get("bot_name"),
                        to=data.get("to")
                        or data.get("open_id")
                        or data.get("chat_id")
                        or data.get("receive_id"),
                        chat_type=data.get("chat_type"),
                        text=str(data.get("text") or ""),
                    )
                    self._send_json(200, result)
                except LookupError as exc:
                    self._send_json(404, {"ok": False, "error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except RuntimeError as exc:
                    self._send_json(503, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    logger.exception("http_api /feishu/send failed")
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            try:
                assert dispatcher is not None
                result = dispatcher.send(
                    to_user_id=data.get("to"),
                    text=str(data.get("text") or ""),
                    file_path=data.get("file_path"),
                    context_token=data.get("context_token"),
                )
                self._send_json(200, result)
            except PermissionError as exc:
                self._send_json(403, {"ok": False, "error": str(exc)})
            except FileNotFoundError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                logger.exception("http_api /send failed")
                self._send_json(500, {"ok": False, "error": str(exc)})

    return BridgeHttpHandler


def start_http_server(
    config: BridgeConfig,
    account: AccountCredentials | None,
    dispatcher: NotifyDispatcher | None,
    wecom_dispatcher: Any | None = None,
    feishu_dispatcher: Any | None = None,
) -> tuple[ThreadingHTTPServer, threading.Thread]:
    handler_cls = make_http_handler(
        config,
        account,
        dispatcher,
        wecom_dispatcher=wecom_dispatcher,
        feishu_dispatcher=feishu_dispatcher,
    )
    server = ThreadingHTTPServer((config.http_api.host, config.http_api.port), handler_cls)
    thread = threading.Thread(target=server.serve_forever, name="wob-http-api", daemon=True)
    thread.start()
    logger.info("HTTP notify API listening on http://%s:%d", config.http_api.host, server.server_port)
    return server, thread
