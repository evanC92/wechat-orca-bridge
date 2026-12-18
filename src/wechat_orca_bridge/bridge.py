"""Main WeChat iLink <-> Orca bridge daemon loop and message dispatcher."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable

from .config import AccountCredentials, BridgeConfig
from .http_api import NotifyDispatcher, start_http_server
from .ilink_client import (
    COOLDOWN_SECONDS,
    ILinkApiError,
    ILinkClient,
    MESSAGE_TYPE_BOT,
    StaleTokenError,
    TYPING_STATUS_CANCEL,
    TYPING_STATUS_TYPING,
)
from .orca_runner import OrcaRunner
from .router import build_agent_prompt, parse_builtin_command, resolve_inbound_route
from .state import StateStore

logger = logging.getLogger(__name__)


class BridgeService:
    """Coordinates iLink long-polling, deduplication, routing, Orca execution, and HTTP notify API."""

    def __init__(
        self,
        account: AccountCredentials,
        config: BridgeConfig,
        state: StateStore,
        client: ILinkClient | None = None,
        orca: OrcaRunner | None = None,
        *,
        async_dispatch: bool = True,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_ms_fn: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self.account = account
        self.config = config
        self.state = state
        self.client = client or ILinkClient(
            base_url=account.base_url,
            cdn_base_url=account.cdn_base_url,
            token=account.bot_token,
            route_tag=config.route_tag,
        )
        self.orca = orca or OrcaRunner()
        self.async_dispatch = async_dispatch
        self._sleep = sleep_fn
        self._now_ms = now_ms_fn
        self._stop_event = threading.Event()
        self._consecutive_failures = 0
        self._send_lock = threading.Lock()
        self._route_locks_guard = threading.Lock()
        self._route_locks: dict[tuple[str, str], threading.Lock] = {}
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wob-dispatch")
        self._pending_futures: set[Future[None]] = set()
        self._typing_tickets: dict[str, str] = {}
        self._wecom_service: object | None = None
        self._feishu_service: object | None = None

    def stop(self) -> None:
        self._stop_event.set()
        for service in (self._wecom_service, self._feishu_service):
            if service is not None:
                try:
                    service.stop()  # type: ignore[attr-defined]
                except Exception:
                    pass

    def _get_route_lock(self, route_name: str, user_id: str) -> threading.Lock:
        key = (route_name, user_id)
        with self._route_locks_guard:
            lock = self._route_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._route_locks[key] = lock
            return lock

    def _safe_send_text(self, to_user_id: str, text: str, context_token: str | None) -> None:
        with self._send_lock:
            self.client.send_text(
                to_user_id=to_user_id,
                text=text,
                context_token=context_token,
                chunk_limit=self.config.poll.text_chunk_limit,
            )

    def _set_typing(self, user_id: str, context_token: str | None, typing: bool) -> None:
        try:
            ticket = self._typing_tickets.get(user_id)
            if not ticket:
                cfg_resp = self.client.get_config(user_id, context_token=context_token)
                ticket = str(cfg_resp.get("typing_ticket") or "").strip()
                if ticket:
                    self._typing_tickets[user_id] = ticket
            if ticket:
                self.client.send_typing(
                    user_id,
                    ticket,
                    status=TYPING_STATUS_TYPING if typing else TYPING_STATUS_CANCEL,
                )
        except Exception as exc:
            logger.debug("Typing indicator update ignored: %s", exc)

    def _process_raw_message(self, raw_msg: dict) -> bool:
        """Process one raw WeixinMessage. Returns True if newly handled, False if skipped/duplicate."""
        msg_type = raw_msg.get("message_type")
        if msg_type == MESSAGE_TYPE_BOT:
            return False

        from_user_id = str(raw_msg.get("from_user_id") or "").strip()
        if not self.config.is_user_allowed(from_user_id):
            logger.warning("Dropping unauthorized inbound message from=%r", from_user_id or "<empty>")
            return False

        # Save context_token before downloading media so replies work even if media fails
        raw_ctx = str(raw_msg.get("context_token") or "").strip() or None
        if raw_ctx:
            self.state.set_context_token(from_user_id, raw_ctx)

        extracted = self.client.extract_inbound_message(
            raw_msg,
            inbox_dir=self.config.inbox_dir,
            download_media=True,
        )

        if not self.state.mark_processed(
            extracted.dedup_key,
            msg_id=extracted.msg_id,
            seq=extracted.seq,
            from_user_id=from_user_id,
        ):
            logger.debug("Skipping duplicate message %s", extracted.dedup_key)
            return False

        context_token = extracted.context_token
        if not context_token:
            cached = self.state.get_context_token(from_user_id)
            context_token = cached[0] if cached else None

        combined_text = extracted.combined_text
        if not combined_text and not extracted.media_files and not extracted.quote_texts:
            logger.debug("Skipping empty message %s", extracted.dedup_key)
            return False

        # Built-in slash commands run synchronously without waking an LLM
        if not extracted.media_files:
            cmd_res = parse_builtin_command(
                combined_text,
                from_user_id,
                self.config,
                self.state,
                account=self.account,
                list_bots_fn=self.orca.list_bots,
            )
            if cmd_res.handled:
                self._safe_send_text(from_user_id, cmd_res.reply_text, context_token)
                return True

        resolution = resolve_inbound_route(
            combined_text,
            self.config,
            list_bots_fn=self.orca.list_bots,
        )
        if resolution.match is None:
            self._safe_send_text(from_user_id, resolution.hint_text, context_token)
            return True

        route_match = resolution.match
        prompt = build_agent_prompt(extracted, route_match, self.config)

        # Send immediate ACK for worktree/file tasks or whenever ack_message is configured
        should_ack = self.config.poll.send_ack and (
            bool(extracted.media_files)
            or route_match.route.target_type == "worktree"
            or bool(route_match.route.ack_message)
        )
        if should_ack:
            ack_text = route_match.route.ack_message or f"已收到，正在转给 {route_match.route.name} 处理…"
            try:
                self._safe_send_text(from_user_id, ack_text, context_token)
            except Exception as exc:
                logger.warning("Failed to send ACK to %s: %s", from_user_id, exc)

        def _execute_turn() -> None:
            route_lock = self._get_route_lock(route_match.route.name, from_user_id)
            with route_lock:
                self._set_typing(from_user_id, context_token, True)
                try:
                    result = self.orca.run_turn(
                        route_match.route,
                        from_user_id,
                        prompt,
                        self.state,
                        wait_timeout_sec=self.config.poll.wait_timeout_sec,
                    )
                    # Re-fetch latest context_token in case user sent another message meanwhile
                    latest_ctx = self.state.get_context_token(from_user_id)
                    reply_ctx = latest_ctx[0] if latest_ctx else context_token

                    if result.status == "timed_out":
                        msg = (
                            f"⏳ [{route_match.route.name}] 任务仍在 Orca 后台处理中"
                            f"（会话 `{result.session_id}`，请求 `{result.request_id}`）。\n"
                            "处理完成后可在 Orca 中查看，或稍后继续在微信追问。"
                        )
                        self._safe_send_text(from_user_id, msg, reply_ctx)
                    elif result.status == "error":
                        msg = f"⚠️ [{route_match.route.name}] Orca 处理失败：{result.error_detail}"
                        self._safe_send_text(from_user_id, msg, reply_ctx)
                    else:
                        reply = result.reply_text.strip() or f"✅ [{route_match.route.name}] 已处理完成（无文本回复）。"
                        self._safe_send_text(from_user_id, reply, reply_ctx)
                except Exception as exc:
                    logger.exception("Orca dispatch failed for route=%s", route_match.route.name)
                    latest_ctx = self.state.get_context_token(from_user_id)
                    reply_ctx = latest_ctx[0] if latest_ctx else context_token
                    try:
                        self._safe_send_text(
                            from_user_id,
                            f"⚠️ [{route_match.route.name}] 调度 Orca 时出错：{exc}",
                            reply_ctx,
                        )
                    except Exception:
                        logger.exception("Failed to deliver error notice to WeChat")
                finally:
                    self._set_typing(from_user_id, context_token, False)

        if self.async_dispatch:
            fut = self._executor.submit(_execute_turn)
            self._pending_futures.add(fut)
            fut.add_done_callback(self._pending_futures.discard)
        else:
            _execute_turn()
        return True

    def poll_once(self) -> int:
        """Execute a single getupdates poll cycle. Returns count of newly processed messages."""
        now_ms = self._now_ms()
        cooldown_until = self.state.get_cooldown_until_ms()
        if cooldown_until > now_ms:
            remaining_sec = max(1, (cooldown_until - now_ms) // 1000)
            logger.warning("Session is in -14 cooldown; sleeping %ds", min(60, remaining_sec))
            self._sleep(min(60.0, float(remaining_sec)))
            return 0
        if cooldown_until > 0:
            self.state.clear_cooldown()

        cursor = self.state.get_cursor()
        try:
            resp = self.client.get_updates(
                get_updates_buf=cursor,
                timeout_ms=self.config.poll.long_poll_timeout_ms,
            )
        except StaleTokenError as exc:
            until_ms = self._now_ms() + COOLDOWN_SECONDS * 1000
            self.state.set_cooldown_until_ms(until_ms)
            self._consecutive_failures = 0
            logger.error("iLink -14 stale token cooldown activated for 1 hour: %s", exc)
            return 0
        except (ILinkApiError, Exception) as exc:
            self._consecutive_failures += 1
            backoff = min(30.0, 2.0 * (2 ** (self._consecutive_failures - 1)))
            logger.warning(
                "getupdates error (failure #%d, backoff %.1fs): %s",
                self._consecutive_failures,
                backoff,
                exc,
            )
            self._sleep(backoff)
            return 0

        self._consecutive_failures = 0

        suggested_timeout = resp.get("longpolling_timeout_ms")
        if isinstance(suggested_timeout, int) and suggested_timeout > 0:
            self.config.poll.long_poll_timeout_ms = suggested_timeout

        next_buf = resp.get("get_updates_buf")
        if isinstance(next_buf, str) and next_buf:
            self.state.set_cursor(next_buf)

        handled = 0
        for msg in resp.get("msgs") or []:
            if isinstance(msg, dict) and self._process_raw_message(msg):
                handled += 1
        return handled

    def run_forever(self) -> None:
        """Start optional HTTP notify server and run the iLink long-poll loop until stopped."""
        wecom_service = None
        wecom_dispatcher = None
        if self.config.wecom.enabled and self.config.wecom.enabled_bots():
            try:
                from .wecom_service import WeComNotifyDispatcher, WeComService

                wecom_service = WeComService(config=self.config, state=self.state, orca=self.orca)
                wecom_service.start_background()
                wecom_dispatcher = WeComNotifyDispatcher(wecom_service)
                self._wecom_service = wecom_service
            except Exception as exc:
                logger.error("WeCom adapter disabled for this run: %s", exc)
                if wecom_service is not None:
                    try:
                        wecom_service.shutdown()
                    except Exception:
                        pass
                wecom_service = None
                wecom_dispatcher = None

        feishu_service = None
        feishu_dispatcher = None
        if self.config.feishu.enabled and self.config.feishu.enabled_bots():
            try:
                from .feishu_service import FeishuNotifyDispatcher, FeishuService

                feishu_service = FeishuService(config=self.config, state=self.state, orca=self.orca)
                feishu_service.start_background()
                feishu_dispatcher = FeishuNotifyDispatcher(feishu_service)
                self._feishu_service = feishu_service
            except Exception as exc:
                logger.error("Feishu adapter disabled for this run: %s", exc)
                if feishu_service is not None:
                    try:
                        feishu_service.shutdown()
                    except Exception:
                        pass
                feishu_service = None
                feishu_dispatcher = None

        http_server = None
        if self.config.http_api.enabled:
            dispatcher = NotifyDispatcher(self.account, self.config, self.state)
            http_server, _ = start_http_server(
                self.config,
                self.account,
                dispatcher,
                wecom_dispatcher=wecom_dispatcher,
                feishu_dispatcher=feishu_dispatcher,
            )

        self.client.notify_start()
        logger.info(
            "wechat-orca-bridge started (bot_id=%s, allow_from=%d, routes=%s, wecom_bots=%s, feishu_bots=%s)",
            self.account.ilink_bot_id,
            len(self.config.allow_from),
            list(self.config.routes.keys()),
            list(wecom_service.connections().keys()) if wecom_service is not None else [],
            list(feishu_service.connections().keys()) if feishu_service is not None else [],
        )
        try:
            while not self._stop_event.is_set():
                self.poll_once()
        finally:
            self.client.notify_stop()
            if wecom_service is not None:
                wecom_service.shutdown()
            if feishu_service is not None:
                feishu_service.shutdown()
            if http_server is not None:
                http_server.shutdown()
                http_server.server_close()
            self._executor.shutdown(wait=False)
            self.client.close()
