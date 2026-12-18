"""Feishu self-built app bot service: routing, fast ACK, async Orca dispatch, proactive push."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Protocol

import httpx

from .config import AccountCredentials, BridgeConfig, FeishuBotConfig
from .feishu_client import (
    THREAD_REPLY_UNSUPPORTED_CODES,
    FeishuApiClient,
    FeishuApiError,
    FeishuBotConnection,
    FeishuConfigError,
    FeishuError,
    TransportFactory,
)
from .feishu_media import FeishuMediaDownloader
from .feishu_protocol import (
    CHAT_TYPE_GROUP,
    FeishuInboundMessage,
    download_feishu_inbound_media,
    parse_message_receive_event,
    resolve_receive_id_type,
    resolve_reply_target,
)
from .http_api import start_http_server
from .orca_runner import OrcaRunner
from .router import (
    build_agent_prompt,
    parse_builtin_command,
    resolve_feishu_binding,
    resolve_feishu_inbound_route,
)
from .state import StateStore

logger = logging.getLogger(__name__)


class FeishuDispatchError(RuntimeError):
    """Raised when a Feishu bot cannot send a proactive message."""


class FeishuNotFoundError(LookupError):
    """Raised when a requested Feishu bot name is not configured."""


class _ConnectionLike(Protocol):
    bot: FeishuBotConfig


class _SlidingWindowLimiter:
    """Per-conversation sliding-window limiter for Feishu outbound messages."""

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


def validate_feishu_config(config: BridgeConfig) -> tuple[list[str], list[str]]:
    """Validate Feishu configuration without exposing secrets. Returns (errors, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []
    feishu = config.feishu
    bots = feishu.bots

    if not bots:
        errors.append(
            "未配置飞书机器人：请在 config.toml 中添加 [[feishu.bots]]，"
            "或设置环境变量 FEISHU_APP_ID 与 FEISHU_APP_SECRET"
        )
    elif not any(bot.enable for bot in bots):
        errors.append("没有启用的飞书机器人（所有机器人 enable=false）")

    seen_names: set[str] = set()
    route_names = set(config.routes.keys())
    bot_names = {r.bot_name.lower() for r in config.routes.values() if r.bot_name}
    for bot in bots:
        if not bot.name:
            errors.append("存在缺少 name 的飞书机器人配置")
            continue
        name_key = bot.name.lower()
        if name_key in seen_names:
            errors.append(f"飞书机器人名称重复: {bot.name}")
        seen_names.add(name_key)
        if not bot.enable:
            warnings.append(f"机器人 '{bot.name}' 已禁用（enable=false）")
            continue
        if not bot.resolve_app_id():
            errors.append(f"机器人 '{bot.name}' 缺少 App ID（app_id / app_id_env）")
        if not bot.resolve_app_secret():
            errors.append(
                f"机器人 '{bot.name}' 缺少 App Secret（请设置 app_secret / app_secret_env={bot.secret_source()}）"
            )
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
        import lark_oapi  # noqa: F401
    except Exception as exc:  # pragma: no cover - dependency is declared
        errors.append(f"缺少 lark-oapi 依赖: {exc}")
    try:
        import websockets  # noqa: F401
    except Exception as exc:  # pragma: no cover - dependency is declared
        errors.append(f"缺少 websockets 依赖: {exc}")

    return errors, warnings


class FeishuService:
    """Coordinates Feishu bot long connections, routing, Orca turns, and proactive push."""

    def __init__(
        self,
        config: BridgeConfig,
        state: StateStore,
        orca: OrcaRunner | None = None,
        *,
        transport_factory: TransportFactory | None = None,
        http_client: httpx.Client | None = None,
        api_client_factory: Callable[[FeishuBotConfig], FeishuApiClient] | None = None,
        async_dispatch: bool = True,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        wait_fn: Callable[[float], Any] | None = None,
    ) -> None:
        self.config = config
        self.feishu = config.feishu
        self.state = state
        self.orca = orca or OrcaRunner()
        self.inbox_dir: Path = self.feishu.inbox_dir or config.inbox_dir
        self._transport_factory = transport_factory
        self._http_client = http_client
        self._api_client_factory = api_client_factory
        self._wait_fn = wait_fn
        self._sleep_fn = sleep_fn
        self._monotonic_fn = monotonic_fn
        self.async_dispatch = async_dispatch

        self._api_clients: dict[str, FeishuApiClient] = {}
        self._api_clients_lock = threading.Lock()
        self._media_downloaders: dict[str, FeishuMediaDownloader] = {}
        self._bot_open_ids: dict[str, str] = {}
        self._bot_open_ids_lock = threading.Lock()
        self._connections: dict[str, FeishuBotConnection] = {}
        self._threads: list[threading.Thread] = []
        self._executors: dict[str, ThreadPoolExecutor] = {}
        self._executor_lock = threading.Lock()
        self._pending_futures: set[Future[None]] = set()
        self._conv_locks: dict[tuple[str, str], threading.Lock] = {}
        self._conv_locks_guard = threading.Lock()
        self._rate_limiter = _SlidingWindowLimiter(
            self.feishu.max_sends_per_minute,
            clock=monotonic_fn,
            sleep_fn=sleep_fn,
        )
        self._stop_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shut_down = False

    # ------------------------------------------------------------------
    # API clients / lifecycle
    # ------------------------------------------------------------------

    def api_client_for(self, bot: FeishuBotConfig) -> FeishuApiClient:
        with self._api_clients_lock:
            client = self._api_clients.get(bot.name)
            if client is not None:
                return client
        if self._api_client_factory is not None:
            client = self._api_client_factory(bot)
        else:
            app_id = bot.resolve_app_id()
            secret = bot.resolve_app_secret()
            if not app_id:
                raise FeishuConfigError(
                    f"Feishu bot '{bot.name}' is missing app_id (config or env)"
                )
            if not secret:
                raise FeishuConfigError(
                    f"Feishu bot '{bot.name}' is missing app_secret "
                    f"(set {bot.secret_source()} or app_secret in config)"
                )
            client = FeishuApiClient(
                app_id,
                secret,
                base_url=self.feishu.base_url,
                http_client=self._http_client,
                timeout_sec=self.feishu.request_timeout_sec,
            )
        with self._api_clients_lock:
            self._api_clients[bot.name] = client
        return client

    def media_downloader_for(self, bot: FeishuBotConfig) -> FeishuMediaDownloader:
        with self._api_clients_lock:
            downloader = self._media_downloaders.get(bot.name)
            if downloader is not None:
                return downloader
        downloader = FeishuMediaDownloader(self.api_client_for(bot))
        with self._api_clients_lock:
            self._media_downloaders[bot.name] = downloader
        return downloader

    def _resolve_bot_open_id(self, bot: FeishuBotConfig) -> str:
        explicit = (bot.bot_open_id or "").strip()
        if explicit:
            return explicit
        with self._bot_open_ids_lock:
            cached = self._bot_open_ids.get(bot.name, "")
        if cached:
            return cached
        try:
            info = self.api_client_for(bot).get_bot_info()
            open_id = str(info.get("open_id") or "").strip()
        except Exception as exc:
            logger.warning("Failed to resolve Feishu bot open_id for '%s': %s", bot.name, exc)
            return ""
        if open_id:
            with self._bot_open_ids_lock:
                self._bot_open_ids[bot.name] = open_id
        return open_id

    def connections(self) -> dict[str, FeishuBotConnection]:
        return dict(self._connections)

    def start_connections(self) -> None:
        if self._connections:
            return
        if not self.feishu.enabled:
            raise FeishuConfigError("飞书适配未启用（[feishu] enabled = false）")
        errors, _warnings = validate_feishu_config(self.config)
        if errors:
            raise FeishuConfigError("; ".join(errors))
        for bot in self.feishu.enabled_bots():
            conn = FeishuBotConnection(
                bot,
                self.feishu,
                on_event=self._on_event,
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
                name=f"wob-feishu-{name}",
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
        with self._api_clients_lock:
            clients = list(self._api_clients.values())
            self._api_clients.clear()
            self._media_downloaders.clear()
        for client in clients:
            try:
                client.close()
            except Exception:
                pass

    def run_forever(
        self,
        *,
        start_http: bool = True,
        wechat_account: AccountCredentials | None = None,
        wechat_dispatcher: Any | None = None,
    ) -> None:
        self.start_background()
        http_server = None
        if start_http and self.config.http_api.enabled and self.feishu.http_api_enabled:
            try:
                http_server, _ = start_http_server(
                    self.config,
                    wechat_account,
                    wechat_dispatcher,
                    feishu_dispatcher=FeishuNotifyDispatcher(self),
                )
            except OSError as exc:
                logger.warning(
                    "Feishu HTTP API could not bind %s:%d (%s); continuing without HTTP push. "
                    "If another bridge process is already running, enable [feishu] there instead.",
                    self.config.http_api.host,
                    self.config.http_api.port,
                    exc,
                )
        logger.info(
            "feishu-run started (bots=%s, base_url=%s, inbox=%s)",
            list(self._connections.keys()),
            self.feishu.base_url,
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
                    max_workers=max(1, self.feishu.max_concurrent_tasks),
                    thread_name_prefix=f"wob-feishu-{bot_name}",
                )
                self._executors[bot_name] = executor
            return executor

    def _on_event(self, payload: dict[str, Any], connection: _ConnectionLike) -> bool:
        """Fast read-thread handler: parse, filter, dedup, then async work."""
        bot = connection.bot
        bot_open_id = self._resolve_bot_open_id(bot)
        try:
            inbound = parse_message_receive_event(
                payload,
                bot_name=bot.name,
                mention_names=bot.mention_names,
                bot_open_id=bot_open_id or None,
            )
        except Exception as exc:
            logger.warning("Feishu bot '%s' invalid event payload: %s", bot.name, exc)
            return False

        if inbound.sender_type and inbound.sender_type.lower() == "app":
            logger.debug("Ignoring Feishu app-sent message (bot=%s)", bot.name)
            return False
        if bot_open_id and inbound.from_user_id == bot_open_id:
            logger.debug("Ignoring Feishu self message (bot=%s)", bot.name)
            return False
        if not inbound.from_user_id or not bot.is_user_allowed(inbound.sender_ids):
            logger.warning(
                "Dropping unauthorized Feishu message (bot=%s from=%r)",
                bot.name,
                inbound.from_user_id or "<empty>",
            )
            return False
        if inbound.chat_type == CHAT_TYPE_GROUP and not inbound.bot_mentioned:
            logger.debug(
                "Ignoring Feishu group message without bot mention (bot=%s chat=%s)",
                bot.name,
                inbound.chat_id,
            )
            return False

        if not self.state.mark_processed(
            inbound.dedup_key,
            msg_id=inbound.msg_id,
            from_user_id=inbound.from_user_id,
        ):
            logger.debug("Skipping duplicate Feishu message %s", inbound.dedup_key)
            return False

        if self.async_dispatch:
            fut = self._get_executor(bot.name).submit(self._process_message, inbound, bot)
            self._pending_futures.add(fut)
            fut.add_done_callback(self._pending_futures.discard)
        else:
            self._process_message(inbound, bot)
        return True

    # Backwards-friendly alias for callers/tests that mirror WeCom naming.
    _on_message_event = _on_event

    def _reply_target(self, inbound: FeishuInboundMessage) -> tuple[str, str]:
        if inbound.chat_id:
            return inbound.chat_id, "chat_id"
        return inbound.from_user_id, "open_id"

    def _send_text(
        self,
        bot: FeishuBotConfig,
        receive_id: str,
        receive_id_type: str,
        text: str,
        *,
        conv_key: str | None = None,
        rate_limit: bool = True,
    ) -> list[dict[str, Any]]:
        if rate_limit:
            self._rate_limiter.acquire(f"{bot.name}:{conv_key or receive_id}")
        return self.api_client_for(bot).send_text(
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            text=text,
            chunk_limit=self.feishu.text_chunk_limit,
        )

    def _resolve_thread_root_id(
        self, bot: FeishuBotConfig, client: FeishuApiClient, thread_id: str
    ) -> str:
        try:
            root_id = client.get_thread_root_message_id(thread_id)
        except Exception as exc:
            logger.warning(
                "Feishu bot '%s' failed to resolve root message for thread '%s': %s; "
                "replying to the triggering message instead",
                bot.name,
                thread_id,
                exc,
            )
            return ""
        if not root_id:
            logger.warning(
                "Feishu bot '%s' thread '%s' returned no root message; "
                "replying to the triggering message instead",
                bot.name,
                thread_id,
            )
        return root_id

    def _send_reply(self, bot: FeishuBotConfig, inbound: FeishuInboundMessage, text: str) -> bool:
        target, id_type = self._reply_target(inbound)
        conv_key = inbound.chat_id or f"p2p:{inbound.from_user_id}"
        client = self.api_client_for(bot)
        thread_root_id = ""
        if (
            inbound.chat_type == CHAT_TYPE_GROUP
            and inbound.thread_id
            and not (inbound.root_id or inbound.parent_id)
        ):
            thread_root_id = self._resolve_thread_root_id(bot, client, inbound.thread_id)
        reply_target = resolve_reply_target(inbound, thread_root_id=thread_root_id)
        self._rate_limiter.acquire(f"{bot.name}:{conv_key}")
        try:
            client.reply_text(
                message_id=reply_target.message_id,
                text=text,
                chunk_limit=self.feishu.text_chunk_limit,
                reply_in_thread=reply_target.reply_in_thread,
            )
            return True
        except FeishuApiError as exc:
            if reply_target.reply_in_thread and exc.code in THREAD_REPLY_UNSUPPORTED_CODES:
                logger.warning(
                    "Feishu bot '%s' reply_in_thread is not supported for message %s "
                    "(code=%s: %s); falling back to a non-thread reply as documented",
                    bot.name,
                    reply_target.message_id,
                    exc.code,
                    exc,
                )
                try:
                    client.reply_text(
                        message_id=reply_target.message_id,
                        text=text,
                        chunk_limit=self.feishu.text_chunk_limit,
                        reply_in_thread=False,
                    )
                    return True
                except Exception as retry_exc:
                    logger.error(
                        "Feishu bot '%s' non-thread reply to message %s failed: %s; "
                        "falling back to direct send to %s",
                        bot.name,
                        reply_target.message_id,
                        retry_exc,
                        target,
                    )
            else:
                logger.error(
                    "Feishu bot '%s' reply API failed for message %s "
                    "(code=%s, http_status=%s): %s; falling back to direct send to %s",
                    bot.name,
                    reply_target.message_id,
                    exc.code,
                    exc.http_status,
                    exc,
                    target,
                )
        except Exception as exc:
            logger.error(
                "Feishu bot '%s' reply API failed for message %s: %s; "
                "falling back to direct send to %s",
                bot.name,
                reply_target.message_id,
                exc,
                target,
            )

        try:
            self._send_text(
                bot,
                target,
                id_type,
                text,
                conv_key=conv_key,
                rate_limit=False,
            )
            return True
        except Exception as exc:
            logger.error(
                "Feishu bot '%s' failed to deliver reply to %s (direct-send fallback failed): %s",
                bot.name,
                target,
                exc,
            )
            return False

    def _feishu_push_hint(self, bot: FeishuBotConfig, inbound: FeishuInboundMessage) -> str:
        if not (self.config.http_api.enabled and self.feishu.http_api_enabled):
            return "本地 Feishu HTTP 推送 API 未开启（暂不支持主动推送）"
        if inbound.chat_type == CHAT_TYPE_GROUP and inbound.chat_id:
            target = inbound.chat_id
            chat_type = "chat_id"
        else:
            target = inbound.from_user_id
            chat_type = "open_id"
        return (
            f"POST http://{self.config.http_api.host}:{self.config.http_api.port}/feishu/send "
            f"(Header `Authorization: Bearer {self.config.http_api.bearer_token}`, "
            f"JSON `{{\"bot\": \"{bot.name}\", \"to\": \"{target}\", "
            f"\"chat_type\": \"{chat_type}\", \"text\": \"...\"}}`)"
        )

    def _process_message(self, inbound: FeishuInboundMessage, bot: FeishuBotConfig) -> None:
        conv_key = inbound.chat_id or f"p2p:{inbound.from_user_id}"
        session_key = f"feishu:{bot.name}:{inbound.from_user_id}"
        sender_ids = inbound.sender_ids or [inbound.from_user_id]

        try:
            # Quick ACK before potentially slow media download / Orca turn.
            if self.feishu.send_ack:
                peek = inbound.combined_text.strip()
                if not peek.startswith("/"):
                    ack_text = bot.ack_message or self.feishu.ack_message or "已收到，正在处理…"
                    self._send_reply(bot, inbound, ack_text)

            if inbound.media_descriptors:
                download_feishu_inbound_media(
                    inbound,
                    inbox_dir=self.inbox_dir,
                    media_saver=self.media_downloader_for(bot),
                    date_str=inbound.date_str,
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
                        f"已收到（消息类型: {inbound.message_type or '未知'}），"
                        "但暂不支持该类型或内容为空。"
                    )
                self._send_reply(bot, inbound, reply)
                return

            binding_route = resolve_feishu_binding(self.config, bot, sender_ids)

            if not inbound.media_files:
                account = AccountCredentials(
                    bot_token="",
                    ilink_bot_id=bot.resolve_app_id(),
                    ilink_user_id=inbound.from_user_id,
                )
                cmd_res = parse_builtin_command(
                    combined_text,
                    session_key,
                    self.config,
                    self.state,
                    account=account,
                    list_bots_fn=self.orca.list_bots,
                    platform_label="飞书",
                    default_route_name=binding_route.name,
                )
                if cmd_res.handled:
                    self._send_reply(bot, inbound, cmd_res.reply_text)
                    return

            resolution = resolve_feishu_inbound_route(
                combined_text,
                self.config,
                bot,
                sender_ids,
                list_bots_fn=self.orca.list_bots,
            )
            if resolution.match is None:
                self._send_reply(bot, inbound, resolution.hint_text or "未找到匹配路由。")
                return

            route_match = resolution.match
            extracted = inbound.extracted
            if extracted is None:
                raise RuntimeError("inbound message extraction returned no ExtractedMessage")
            push_hint = self._feishu_push_hint(bot, inbound)
            prompt = build_agent_prompt(
                extracted,
                route_match,
                self.config,
                platform="Feishu",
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
                        "Feishu Orca dispatch failed (bot=%s route=%s)",
                        bot.name,
                        route_match.route.name,
                    )
                    self._send_reply(
                        bot,
                        inbound,
                        f"⚠️ [{route_match.route.name}] 调度 Orca 时出错：{exc}",
                    )
                    return

            if result.status == "timed_out":
                reply = (
                    f"⏳ [{route_match.route.name}] 任务仍在 Orca 后台处理中"
                    f"（会话 `{result.session_id}`，请求 `{result.request_id}`）。\n"
                    "处理完成后可在 Orca 中查看，或稍后继续在飞书追问。"
                )
            elif result.status == "error":
                reply = f"⚠️ [{route_match.route.name}] Orca 处理失败：{result.error_detail}"
            else:
                reply = result.reply_text.strip() or (
                    f"✅ [{route_match.route.name}] 已处理完成（无文本回复）。"
                )
            self._send_reply(bot, inbound, reply)
        except Exception as exc:
            logger.exception(
                "Feishu message processing failed (bot=%s dedup=%s)", bot.name, inbound.dedup_key
            )
            try:
                self._send_reply(bot, inbound, f"⚠️ 飞书消息处理失败：{exc}")
            except Exception:
                logger.exception("Failed to deliver Feishu error notice")

    # ------------------------------------------------------------------
    # Proactive push
    # ------------------------------------------------------------------

    def find_bot(self, bot_name: str | None) -> FeishuBotConfig:
        bots = self.feishu.enabled_bots()
        if not bots:
            raise FeishuNotFoundError("No Feishu bots configured")
        if not bot_name or not str(bot_name).strip():
            if len(bots) == 1:
                return bots[0]
            raise ValueError("bot is required when multiple Feishu bots are configured")
        target = str(bot_name).strip()
        for bot in bots:
            if bot.name == target:
                return bot
        for bot in bots:
            if bot.name.lower() == target.lower():
                return bot
        raise FeishuNotFoundError(f"Unknown Feishu bot: {target}")

    def send_proactive(
        self,
        *,
        bot_name: str | None = None,
        to: str | None = None,
        chat_type: str | None = None,
        text: str = "",
    ) -> dict[str, Any]:
        bot = self.find_bot(bot_name)
        target = (to or "").strip()
        if not target:
            raise ValueError("Missing 'to' target for Feishu message")
        if not (text or "").strip():
            raise ValueError("At least one of 'text' must be provided")
        receive_id_type = resolve_receive_id_type(chat_type, to=target)

        self._rate_limiter.acquire(f"{bot.name}:{target}")
        try:
            results = self.api_client_for(bot).send_text(
                receive_id=target,
                receive_id_type=receive_id_type,
                text=text,
                chunk_limit=self.feishu.text_chunk_limit,
            )
        except FeishuError as exc:
            raise FeishuDispatchError(str(exc)) from exc

        message_ids = [
            str(item.get("message_id") or "")
            for item in results
            if isinstance(item, dict) and item.get("message_id")
        ]
        return {
            "ok": True,
            "bot": bot.name,
            "to": target,
            "receive_id_type": receive_id_type,
            "sent_count": len(results),
            "message_ids": message_ids,
        }


class FeishuNotifyDispatcher:
    """Adapter used by the local HTTP API for ``POST /feishu/send``."""

    def __init__(self, service: FeishuService) -> None:
        self.service = service

    @property
    def bot_names(self) -> list[str]:
        return [bot.name for bot in self.service.feishu.enabled_bots()]

    @property
    def connected_bot_names(self) -> list[str]:
        return [
            name
            for name, conn in self.service.connections().items()
            if getattr(conn, "connected", False)
        ]

    def send(
        self,
        *,
        bot_name: str | None = None,
        to: str | None = None,
        chat_type: str | None = None,
        text: str = "",
    ) -> dict[str, Any]:
        return self.service.send_proactive(
            bot_name=bot_name,
            to=to,
            chat_type=chat_type,
            text=text,
        )
