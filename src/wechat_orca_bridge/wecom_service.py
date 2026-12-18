"""WeCom intelligent-bot service: routing, fast ACK, async Orca dispatch, proactive push."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Protocol

import httpx

from .config import AccountCredentials, BridgeConfig, WeComBotConfig
from .http_api import start_http_server
from .orca_runner import OrcaRunner
from .router import (
    build_agent_prompt,
    parse_builtin_command,
    resolve_wecom_binding,
    resolve_wecom_inbound_route,
)
from .state import StateStore
from .wecom_client import (
    TransportFactory,
    WeComBotConnection,
    WeComConfigError,
)
from .wecom_media import WeComMediaDownloader
from .wecom_protocol import (
    build_send_msg_frame,
    build_stream_reply_frame,
    build_stream_reply_frames,
    build_welcome_frame,
    frame_req_id,
    new_stream_id,
    parse_chat_type,
    parse_event_callback,
    parse_msg_callback,
    resolve_msg_id,
)

logger = logging.getLogger(__name__)


class WeComDispatchError(RuntimeError):
    """Raised when a WeCom bot cannot currently send (e.g. disconnected)."""


class WeComNotFoundError(LookupError):
    """Raised when a requested WeCom bot name is not configured."""


class _ConnectionLike(Protocol):
    bot: WeComBotConfig

    def send_frame(self, payload: dict[str, Any]) -> bool: ...


class _SlidingWindowLimiter:
    """Per-conversation sliding-window limiter for WeCom outbound messages."""

    def __init__(
        self,
        max_per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.max_per_minute = max(0, int(max_per_minute))
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def acquire(self, key: str) -> None:
        if self.max_per_minute <= 0:
            return
        while True:
            with self._lock:
                now = self._clock()
                bucket = self._events.setdefault(key, deque())
                while bucket and now - bucket[0] >= 60.0:
                    bucket.popleft()
                if len(bucket) < self.max_per_minute:
                    bucket.append(now)
                    return
                wait = max(0.05, 60.0 - (now - bucket[0]) + 0.01)
            self._sleep_fn(wait)


def validate_wecom_config(config: BridgeConfig) -> tuple[list[str], list[str]]:
    """Validate WeCom configuration without exposing secrets. Returns (errors, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []
    wecom = config.wecom
    bots = wecom.bots

    if not bots:
        errors.append(
            "未配置企业微信机器人：请在 config.toml 中添加 [[wecom.bots]]，"
            "或设置环境变量 WECOM_BOT_ID 与 WECOM_SECRET"
        )
    elif not any(bot.enable for bot in bots):
        errors.append("没有启用的企业微信机器人（所有机器人 enable=false）")

    seen_names: set[str] = set()
    for bot in bots:
        if not bot.name:
            errors.append("存在缺少 name 的企业微信机器人配置")
            continue
        name_key = bot.name.lower()
        if name_key in seen_names:
            errors.append(f"企业微信机器人名称重复: {bot.name}")
        seen_names.add(name_key)
        if not bot.enable:
            warnings.append(f"机器人 '{bot.name}' 已禁用（enable=false）")
            continue
        if not bot.resolve_bot_id():
            errors.append(f"机器人 '{bot.name}' 缺少 BotID（bot_id / bot_id_env）")
        if not bot.resolve_secret():
            errors.append(
                f"机器人 '{bot.name}' 缺少 Secret（请设置 secret / secret_env={bot.secret_source()}）"
            )
        route_names = set(config.routes.keys())
        bot_names = {r.bot_name.lower() for r in config.routes.values() if r.bot_name}
        if bot.route and bot.route not in route_names and bot.route.lower() not in bot_names and not bot.orca_bot:
            warnings.append(
                f"机器人 '{bot.name}' 的 route='{bot.route}' 不在 [routes] 中，将按 Orca Bot 名称解析"
            )
        for mapping in bot.user_routes:
            if not mapping.orca_bot and not mapping.route:
                warnings.append(
                    f"机器人 '{bot.name}' 用户路由 '{mapping.userid}' 未设置 orca_bot 或 route"
                )
            elif (
                mapping.route
                and mapping.route not in route_names
                and mapping.route.lower() not in bot_names
                and not mapping.orca_bot
            ):
                warnings.append(
                    f"机器人 '{bot.name}' 用户路由 '{mapping.userid}' 的 route='{mapping.route}' 不在 [routes] 中"
                )

    try:
        import websockets  # noqa: F401
    except Exception as exc:  # pragma: no cover - dependency is declared
        errors.append(f"缺少 websockets 依赖: {exc}")

    return errors, warnings


class WeComService:
    """Coordinates WeCom bot long connections, routing, Orca turns, and proactive push."""

    def __init__(
        self,
        config: BridgeConfig,
        state: StateStore,
        orca: OrcaRunner | None = None,
        *,
        transport_factory: TransportFactory | None = None,
        http_client: httpx.Client | None = None,
        async_dispatch: bool = True,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        wait_fn: Callable[[float], Any] | None = None,
    ) -> None:
        self.config = config
        self.wecom = config.wecom
        self.state = state
        self.orca = orca or OrcaRunner()
        self.inbox_dir: Path = self.wecom.inbox_dir or config.inbox_dir
        self._transport_factory = transport_factory
        self._wait_fn = wait_fn
        self._sleep_fn = sleep_fn
        self._monotonic_fn = monotonic_fn
        self.async_dispatch = async_dispatch

        self._media_downloader = WeComMediaDownloader(http_client=http_client)
        self._connections: dict[str, WeComBotConnection] = {}
        self._threads: list[threading.Thread] = []
        self._executors: dict[str, ThreadPoolExecutor] = {}
        self._executor_lock = threading.Lock()
        self._pending_futures: set[Future[None]] = set()
        self._conv_locks: dict[tuple[str, str], threading.Lock] = {}
        self._conv_locks_guard = threading.Lock()
        self._rate_limiter = _SlidingWindowLimiter(
            self.wecom.max_sends_per_minute,
            clock=monotonic_fn,
            sleep_fn=sleep_fn,
        )
        self._stop_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shut_down = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def connections(self) -> dict[str, WeComBotConnection]:
        return dict(self._connections)

    def start_connections(self) -> None:
        if self._connections:
            return
        if not self.wecom.enabled:
            raise WeComConfigError("企业微信适配未启用（[wecom] enabled = false）")
        errors, _warnings = validate_wecom_config(self.config)
        if errors:
            raise WeComConfigError("; ".join(errors))
        for bot in self.wecom.enabled_bots():
            conn = WeComBotConnection(
                bot,
                self.wecom,
                on_msg_callback=self._on_msg_callback,
                on_event_callback=self._on_event_callback,
                transport_factory=self._transport_factory,
                wait_fn=self._wait_fn,
                monotonic_fn=self._monotonic_fn,
            )
            self._connections[bot.name] = conn

    def start_background(self) -> None:
        self.start_connections()
        for name, conn in self._connections.items():
            thread = threading.Thread(
                target=conn.run_forever,
                name=f"wob-wecom-{name}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop_event.set()
        for conn in list(self._connections.values()):
            stop_fn = getattr(conn, "stop", None)
            if callable(stop_fn):
                try:
                    stop_fn()
                except Exception:
                    pass

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shut_down:
                return
            self._shut_down = True
        self.stop()
        for thread in self._threads:
            thread.join(timeout=5.0)
        with self._executor_lock:
            executors = list(self._executors.values())
            self._executors.clear()
        for executor in executors:
            executor.shutdown(wait=False, cancel_futures=True)
        self._media_downloader.close()

    def run_forever(
        self,
        *,
        start_http: bool = True,
        wechat_account: AccountCredentials | None = None,
        wechat_dispatcher: Any | None = None,
    ) -> None:
        self.start_background()
        http_server = None
        if start_http and self.config.http_api.enabled and self.wecom.http_api_enabled:
            try:
                http_server, _ = start_http_server(
                    self.config,
                    wechat_account,
                    wechat_dispatcher,
                    wecom_dispatcher=WeComNotifyDispatcher(self),
                )
            except OSError as exc:
                logger.warning(
                    "WeCom HTTP API could not bind %s:%d (%s); continuing without HTTP push. "
                    "If the personal WeChat bridge is already running, enable [wecom] there instead.",
                    self.config.http_api.host,
                    self.config.http_api.port,
                    exc,
                )
        logger.info(
            "wecom-run started (bots=%s, ws=%s, inbox=%s)",
            list(self._connections.keys()),
            self.wecom.ws_url,
            self.inbox_dir,
        )
        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(0.5)
        finally:
            if http_server is not None:
                http_server.shutdown()
                http_server.server_close()
            self.shutdown()

    # ------------------------------------------------------------------
    # Inbound handling
    # ------------------------------------------------------------------

    def _get_conv_lock(self, bot_name: str, conv_key: str) -> threading.Lock:
        key = (bot_name, conv_key)
        with self._conv_locks_guard:
            lock = self._conv_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._conv_locks[key] = lock
            return lock

    def _get_executor(self, bot_name: str) -> ThreadPoolExecutor:
        with self._executor_lock:
            executor = self._executors.get(bot_name)
            if executor is None:
                executor = ThreadPoolExecutor(
                    max_workers=max(1, self.wecom.max_concurrent_tasks),
                    thread_name_prefix=f"wob-wecom-{bot_name}",
                )
                self._executors[bot_name] = executor
            return executor

    def _preserve_at_names(self) -> list[str]:
        names: list[str] = []
        for route in self.config.routes.values():
            if route.bot_name:
                names.append(route.bot_name)
            for prefix in route.prefixes:
                if prefix.startswith("@") and len(prefix) > 1:
                    names.append(prefix[1:])
        return names

    @staticmethod
    def _peek_raw_text(body: dict[str, Any]) -> str:
        msgtype = str(body.get("msgtype") or "").strip().lower()
        if msgtype == "text":
            return str((body.get("text") or {}).get("content") or "")
        if msgtype == "mixed":
            mixed = body.get("mixed") if isinstance(body.get("mixed"), dict) else {}
            items = mixed.get("msg_item") or mixed.get("items") or []
            parts = []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("msgtype") == "text":
                        parts.append(str((item.get("text") or {}).get("content") or ""))
            return "\n".join(parts)
        return ""

    def _on_msg_callback(self, frame: dict[str, Any], connection: _ConnectionLike) -> bool:
        """Fast read-thread handler: allowlist, dedup, quick ACK stream, async work."""
        bot = connection.bot
        body = frame.get("body") if isinstance(frame.get("body"), dict) else {}
        from_obj = body.get("from") if isinstance(body.get("from"), dict) else {}
        userid = str(from_obj.get("userid") or "").strip()
        if not userid or not bot.is_user_allowed(userid):
            logger.warning(
                "Dropping unauthorized WeCom message (bot=%s from=%r)", bot.name, userid or "<empty>"
            )
            return False

        msgid = resolve_msg_id(body)
        dedup_key = f"wecom:{bot.name}:{msgid}"
        if not self.state.mark_processed(dedup_key, msg_id=msgid, from_user_id=userid):
            logger.debug("Skipping duplicate WeCom message %s", dedup_key)
            return False

        req_id = frame_req_id(frame)
        stream_id = new_stream_id()
        if self.wecom.send_ack and req_id:
            peek = self._peek_raw_text(body).strip()
            if not peek.startswith("/"):
                ack_text = self.wecom.ack_message or "已收到，正在处理…"
                connection.send_frame(
                    build_stream_reply_frame(
                        req_id, ack_text, stream_id=stream_id, finish=False
                    )
                )

        if self.async_dispatch:
            fut = self._get_executor(bot.name).submit(
                self._process_message, frame, bot, connection, req_id, stream_id, dedup_key
            )
            self._pending_futures.add(fut)
            fut.add_done_callback(self._pending_futures.discard)
        else:
            self._process_message(frame, bot, connection, req_id, stream_id, dedup_key)
        return True

    def _send_final(
        self,
        connection: _ConnectionLike,
        bot: WeComBotConfig,
        conv_key: str,
        req_id: str,
        stream_id: str | None,
        text: str,
    ) -> bool:
        if not req_id:
            logger.warning("WeCom bot '%s' reply dropped: missing headers.req_id", bot.name)
            return False
        self._rate_limiter.acquire(f"{bot.name}:{conv_key}")
        frames = build_stream_reply_frames(
            req_id,
            text,
            stream_id=stream_id,
            finish=True,
            chunk_limit=self.wecom.text_chunk_limit,
        )
        ok = True
        for frame in frames:
            if not connection.send_frame(frame):
                logger.warning(
                    "WeCom bot '%s' failed to deliver reply frame (req_id=%s)",
                    bot.name,
                    req_id,
                )
                ok = False
        return ok

    def _wecom_push_hint(
        self,
        bot: WeComBotConfig,
        userid: str,
        chat_id: str,
        chat_type: str,
    ) -> str:
        if not (self.config.http_api.enabled and self.wecom.http_api_enabled):
            return "本地 WeCom HTTP 推送 API 未开启（暂不支持主动推送）"
        target = chat_id or userid
        type_int = 1 if chat_type == "single" else 2
        return (
            f"POST http://{self.config.http_api.host}:{self.config.http_api.port}/wecom/send "
            f"(Header `Authorization: Bearer {self.config.http_api.bearer_token}`, "
            f"JSON `{{\"bot\": \"{bot.name}\", \"chatid\": \"{target}\", "
            f"\"chat_type\": {type_int}, \"text\": \"...\"}}`)"
        )

    def _process_message(
        self,
        frame: dict[str, Any],
        bot: WeComBotConfig,
        connection: _ConnectionLike,
        req_id: str,
        stream_id: str,
        dedup_key: str,
    ) -> None:
        body = frame.get("body") if isinstance(frame.get("body"), dict) else {}
        from_obj = body.get("from") if isinstance(body.get("from"), dict) else {}
        userid = str(from_obj.get("userid") or "").strip()
        chat_id = str(body.get("chatid") or "").strip()
        conv_key = chat_id or f"single:{userid}"
        session_key = f"wecom:{bot.name}:{userid}"

        try:
            mention_names = [*bot.mention_names, bot.name]
            inbound = parse_msg_callback(
                frame,
                bot_name=bot.name,
                inbox_dir=self.inbox_dir,
                download_media=True,
                media_saver=self._media_downloader,
                mention_names=mention_names,
                preserve_at_names=self._preserve_at_names(),
            )
            combined_text = inbound.combined_text

            if not combined_text and not inbound.media_files:
                if inbound.media_errors:
                    reply = (
                        "⚠️ 附件下载失败，暂时无法读取该附件："
                        + "；".join(inbound.media_errors)
                        + "。请稍后重试，或直接发送文字说明。"
                    )
                else:
                    reply = (
                        f"已收到（消息类型: {inbound.msg_type or '未知'}），"
                        "但暂不支持该类型或内容为空。"
                    )
                self._send_final(connection, bot, conv_key, req_id, stream_id, reply)
                return

            binding_route = resolve_wecom_binding(self.config, bot, userid)

            if not inbound.media_files:
                account = AccountCredentials(
                    bot_token="",
                    ilink_bot_id=bot.resolve_bot_id(),
                    ilink_user_id=userid,
                )
                cmd_res = parse_builtin_command(
                    combined_text,
                    session_key,
                    self.config,
                    self.state,
                    account=account,
                    list_bots_fn=self.orca.list_bots,
                    platform_label="企业微信",
                    default_route_name=binding_route.name,
                )
                if cmd_res.handled:
                    self._send_final(
                        connection, bot, conv_key, req_id, stream_id, cmd_res.reply_text
                    )
                    return

            resolution = resolve_wecom_inbound_route(
                combined_text,
                self.config,
                bot,
                userid,
                list_bots_fn=self.orca.list_bots,
            )
            if resolution.match is None:
                self._send_final(
                    connection,
                    bot,
                    conv_key,
                    req_id,
                    stream_id,
                    resolution.hint_text or "未找到匹配路由。",
                )
                return

            route_match = resolution.match
            extracted = inbound.extracted
            if extracted is None:
                raise RuntimeError("inbound message extraction returned no ExtractedMessage")
            push_hint = self._wecom_push_hint(bot, userid, chat_id, inbound.chat_type)
            prompt = build_agent_prompt(
                extracted,
                route_match,
                self.config,
                platform="WeCom",
                push_hint=push_hint,
            )
            if inbound.media_errors:
                prompt += "\n\n[附件下载警告]\n" + "\n".join(inbound.media_errors)

            with self._get_conv_lock(bot.name, conv_key):
                try:
                    result = self.orca.run_turn(
                        route_match.route,
                        session_key,
                        prompt,
                        self.state,
                        wait_timeout_sec=self.config.poll.wait_timeout_sec,
                    )
                except Exception as exc:
                    logger.exception(
                        "WeCom Orca dispatch failed (bot=%s route=%s)",
                        bot.name,
                        route_match.route.name,
                    )
                    self._send_final(
                        connection,
                        bot,
                        conv_key,
                        req_id,
                        stream_id,
                        f"⚠️ [{route_match.route.name}] 调度 Orca 时出错：{exc}",
                    )
                    return

            if result.status == "timed_out":
                reply = (
                    f"⏳ [{route_match.route.name}] 任务仍在 Orca 后台处理中"
                    f"（会话 `{result.session_id}`，请求 `{result.request_id}`）。\n"
                    "处理完成后可在 Orca 中查看，或稍后继续在企业微信追问。"
                )
            elif result.status == "error":
                reply = f"⚠️ [{route_match.route.name}] Orca 处理失败：{result.error_detail}"
            else:
                reply = result.reply_text.strip() or (
                    f"✅ [{route_match.route.name}] 已处理完成（无文本回复）。"
                )
            self._send_final(connection, bot, conv_key, req_id, stream_id, reply)
        except Exception as exc:
            logger.exception(
                "WeCom message processing failed (bot=%s dedup=%s)", bot.name, dedup_key
            )
            try:
                self._send_final(
                    connection,
                    bot,
                    conv_key,
                    req_id,
                    stream_id,
                    f"⚠️ 企业微信消息处理失败：{exc}",
                )
            except Exception:
                logger.exception("Failed to deliver WeCom error notice")

    def _on_event_callback(self, frame: dict[str, Any], connection: _ConnectionLike) -> None:
        bot = connection.bot
        try:
            event = parse_event_callback(frame, bot_name=bot.name)
        except Exception as exc:
            logger.warning("WeCom bot '%s' invalid event frame: %s", bot.name, exc)
            return
        if event.event_type == "enter_chat":
            if bot.welcome_message and event.req_id:
                connection.send_frame(build_welcome_frame(event.req_id, bot.welcome_message))
        elif event.event_type == "disconnected_event":
            logger.warning(
                "WeCom bot '%s' was disconnected by a newer connection", bot.name
            )
        else:
            logger.debug(
                "WeCom bot '%s' event %s from=%s", bot.name, event.event_type, event.from_user_id
            )

    # ------------------------------------------------------------------
    # Proactive push
    # ------------------------------------------------------------------

    def find_bot(self, bot_name: str | None) -> WeComBotConfig:
        bots = self.wecom.enabled_bots()
        if not bots:
            raise WeComNotFoundError("No WeCom bots configured")
        if not bot_name or not str(bot_name).strip():
            if len(bots) == 1:
                return bots[0]
            raise ValueError("bot is required when multiple WeCom bots are configured")
        target = str(bot_name).strip()
        for bot in bots:
            if bot.name == target:
                return bot
        for bot in bots:
            if bot.name.lower() == target.lower():
                return bot
        raise WeComNotFoundError(f"Unknown WeCom bot: {target}")

    def send_proactive(
        self,
        *,
        bot_name: str | None = None,
        chatid: str | None = None,
        text: str = "",
        chat_type: int | str | None = None,
    ) -> dict[str, Any]:
        bot = self.find_bot(bot_name)
        target = (chatid or "").strip()
        if not target:
            raise ValueError("Missing 'to'/'chatid' target for WeCom message")
        if not (text or "").strip():
            raise ValueError("At least one of 'text' must be provided")
        parsed_chat_type = parse_chat_type(chat_type)

        connection = self._connections.get(bot.name)
        if connection is None or not getattr(connection, "connected", False):
            raise WeComDispatchError(f"WeCom bot '{bot.name}' is not connected")

        self._rate_limiter.acquire(f"{bot.name}:{target}")
        frame = build_send_msg_frame(target, text, chat_type=parsed_chat_type)
        if not connection.send_frame(frame):
            raise WeComDispatchError(f"WeCom bot '{bot.name}' failed to send message")
        return {
            "ok": True,
            "bot": bot.name,
            "chatid": target,
            "chat_type": parsed_chat_type,
            "req_id": frame["headers"]["req_id"],
        }


class WeComNotifyDispatcher:
    """Adapter used by the local HTTP API for ``POST /wecom/send``."""

    def __init__(self, service: WeComService) -> None:
        self.service = service

    @property
    def bot_names(self) -> list[str]:
        return [bot.name for bot in self.service.wecom.enabled_bots()]

    @property
    def connected_bot_names(self) -> list[str]:
        return [
            name for name, conn in self.service.connections().items() if getattr(conn, "connected", False)
        ]

    def send(
        self,
        *,
        bot_name: str | None = None,
        chatid: str | None = None,
        chat_type: int | str | None = None,
        text: str = "",
    ) -> dict[str, Any]:
        return self.service.send_proactive(
            bot_name=bot_name,
            chatid=chatid,
            chat_type=chat_type,
            text=text,
        )
