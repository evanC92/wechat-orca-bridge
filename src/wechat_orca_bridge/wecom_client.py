"""WeCom intelligent-bot long-connection client (WebSocket transport + reconnect loop)."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Protocol

from .config import WeComBotConfig, WeComConfig
from .wecom_protocol import (
    CMD_EVENT_CALLBACK,
    CMD_MSG_CALLBACK,
    build_ping_frame,
    build_subscribe_frame,
    frame_errcode,
    frame_req_id,
    parse_event_callback,
    parse_frame,
    new_req_id,
)

logger = logging.getLogger(__name__)


class WeComError(Exception):
    """Base WeCom exception."""


class WeComConfigError(WeComError):
    """Raised when a bot's BotID/Secret configuration is incomplete."""


class WeComSubscribeError(WeComError):
    """Raised when aibot_subscribe is rejected or times out."""


class WeComDisconnectedError(WeComError):
    """Raised when the server sends disconnected_event (a newer connection kicked us)."""


class WeComTransport(Protocol):
    def send_json(self, payload: dict[str, Any]) -> None: ...

    def recv_json(self, timeout: float | None = None) -> dict[str, Any] | None: ...

    def close(self) -> None: ...


class WebSocketTransport:
    """Real transport backed by ``websockets.sync.client`` (application-level ping)."""

    def __init__(self, ws_url: str, connect_timeout_sec: float = 10.0) -> None:
        from websockets.sync.client import connect

        self._conn = connect(
            ws_url,
            open_timeout=connect_timeout_sec,
            close_timeout=2.0,
            ping_interval=None,
            max_size=8 * 1024 * 1024,
        )

    def send_json(self, payload: dict[str, Any]) -> None:
        self._conn.send(json.dumps(payload, ensure_ascii=False))

    def recv_json(self, timeout: float | None = None) -> dict[str, Any] | None:
        try:
            raw = self._conn.recv(timeout=timeout)
        except TimeoutError:
            return None
        return parse_frame(raw)

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass


TransportFactory = Callable[[str, float], WeComTransport]


def default_transport_factory(ws_url: str, connect_timeout_sec: float) -> WeComTransport:
    return WebSocketTransport(ws_url, connect_timeout_sec=connect_timeout_sec)


class WeComBotConnection:
    """Maintains one bot's long connection with subscribe, heartbeat, and reconnect."""

    def __init__(
        self,
        bot: WeComBotConfig,
        wecom_config: WeComConfig,
        *,
        on_msg_callback: Callable[[dict[str, Any], "WeComBotConnection"], None] | None = None,
        on_event_callback: Callable[[dict[str, Any], "WeComBotConnection"], None] | None = None,
        transport_factory: TransportFactory | None = None,
        wait_fn: Callable[[float], Any] | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.bot = bot
        self.config = wecom_config
        self._on_msg_callback = on_msg_callback
        self._on_event_callback = on_event_callback
        self._transport_factory = transport_factory or default_transport_factory
        self._wait_fn = wait_fn
        self._monotonic = monotonic_fn

        self._stop_event = threading.Event()
        self._connected = threading.Event()
        self._transport: WeComTransport | None = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._subscribed_generation = 0

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def stop(self) -> None:
        self._stop_event.set()
        with self._write_lock:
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

    def send_frame(self, payload: dict[str, Any]) -> bool:
        """Thread-safe JSON send. Returns False when not connected."""
        with self._write_lock:
            transport = self._transport
            if transport is None or not self._connected.is_set():
                logger.debug("WeCom bot '%s' not connected; dropping outbound frame cmd=%s", self.bot.name, payload.get("cmd"))
                return False
            try:
                transport.send_json(payload)
                return True
            except Exception as exc:
                logger.warning("WeCom bot '%s' send failed (cmd=%s): %s", self.bot.name, payload.get("cmd"), exc)
                return False

    def _handle_frame(self, frame: dict[str, Any]) -> None:
        cmd = str(frame.get("cmd") or "").strip()
        if cmd == CMD_MSG_CALLBACK:
            if self._on_msg_callback is not None:
                try:
                    self._on_msg_callback(frame, self)
                except Exception:
                    logger.exception("WeCom bot '%s' message handler failed", self.bot.name)
            return

        if cmd == CMD_EVENT_CALLBACK:
            if self._on_event_callback is not None:
                try:
                    self._on_event_callback(frame, self)
                except Exception:
                    logger.exception("WeCom bot '%s' event handler failed", self.bot.name)
            try:
                event = parse_event_callback(frame, bot_name=self.bot.name)
            except Exception:
                return
            if event.event_type == "disconnected_event":
                logger.warning(
                    "WeCom bot '%s' received disconnected_event (possibly another connection took over)",
                    self.bot.name,
                )
                raise WeComDisconnectedError(
                    "disconnected_event: another connection replaced this bot's long connection"
                )
            return

        # Command response frame (subscribe/ping/respond/send).
        req_id = frame_req_id(frame)
        errcode = frame_errcode(frame)
        if errcode is not None and errcode != 0:
            logger.warning(
                "WeCom bot '%s' command response error (req_id=%s errcode=%s errmsg=%s)",
                self.bot.name,
                req_id,
                errcode,
                frame.get("errmsg", ""),
            )
        else:
            logger.debug("WeCom bot '%s' command response ok (req_id=%s)", self.bot.name, req_id)

    def _run_session(self) -> None:
        bot_id = self.bot.resolve_bot_id()
        secret = self.bot.resolve_secret()
        if not bot_id:
            raise WeComConfigError(f"WeCom bot '{self.bot.name}' is missing bot_id (config or env)")
        if not secret:
            raise WeComConfigError(f"WeCom bot '{self.bot.name}' is missing secret (config or env)")

        transport = self._transport_factory(self.config.ws_url, self.config.connect_timeout_sec)
        with self._state_lock:
            self._transport = transport
            self._connected.clear()

        try:
            subscribe_req_id = new_req_id()
            with self._write_lock:
                transport.send_json(build_subscribe_frame(bot_id, secret, req_id=subscribe_req_id))

            subscribed = False
            buffered: list[dict[str, Any]] = []
            deadline = self._monotonic() + max(2.0, self.config.connect_timeout_sec)
            heartbeat_interval = max(0.05, float(self.config.heartbeat_interval_sec))
            next_heartbeat = 0.0
            recv_timeout = max(0.05, float(self.config.recv_timeout_sec))

            while not self._stop_event.is_set():
                now = self._monotonic()
                if subscribed and now >= next_heartbeat:
                    self.send_frame(build_ping_frame())
                    next_heartbeat = now + heartbeat_interval

                frame = transport.recv_json(timeout=recv_timeout)
                if frame is None:
                    if not subscribed and self._monotonic() >= deadline:
                        raise WeComSubscribeError(
                            f"timed out waiting for aibot_subscribe response for bot '{self.bot.name}'"
                        )
                    continue
                if not isinstance(frame, dict):
                    logger.warning("WeCom bot '%s' received non-object frame; ignoring", self.bot.name)
                    continue

                if not subscribed:
                    req_id = frame_req_id(frame)
                    errcode = frame_errcode(frame)
                    is_subscribe_response = req_id == subscribe_req_id or (
                        not frame.get("cmd") and errcode is not None
                    )
                    if not is_subscribe_response:
                        # A callback can race ahead of the subscribe response; process after ack.
                        if len(buffered) < 200:
                            buffered.append(frame)
                        continue
                    if errcode not in (None, 0):
                        raise WeComSubscribeError(
                            f"aibot_subscribe rejected for bot '{self.bot.name}': "
                            f"errcode={errcode} errmsg={frame.get('errmsg', '')}"
                        )
                    subscribed = True
                    with self._state_lock:
                        self._subscribed_generation += 1
                    self._connected.set()
                    next_heartbeat = self._monotonic() + heartbeat_interval
                    logger.info(
                        "WeCom bot '%s' subscribed (bot_id=%s, ws=%s)",
                        self.bot.name,
                        bot_id,
                        self.config.ws_url,
                    )
                    for pending in buffered:
                        self._handle_frame(pending)
                    buffered.clear()
                    continue

                self._handle_frame(frame)
        finally:
            self._connected.clear()
            with self._state_lock:
                if self._transport is transport:
                    self._transport = None
            try:
                transport.close()
            except Exception:
                pass

    def run_forever(self) -> None:
        """Run reconnect loop with exponential backoff until ``stop()`` is called."""
        attempt = 0
        while not self._stop_event.is_set():
            gen_before = self._subscribed_generation
            err: Exception | None = None
            try:
                self._run_session()
            except WeComConfigError as exc:
                # Configuration errors will not heal on reconnect; surface and stop.
                logger.error("WeCom bot '%s' configuration error: %s", self.bot.name, exc)
                return
            except Exception as exc:
                err = exc
            if self._stop_event.is_set():
                break
            if self._subscribed_generation != gen_before:
                attempt = 0
            attempt += 1
            delay = min(
                self.config.reconnect_max_delay_sec,
                self.config.reconnect_base_delay_sec * (2 ** (attempt - 1)),
            )
            logger.warning(
                "WeCom bot '%s' connection closed (%s); reconnecting in %.1fs (attempt %d)",
                self.bot.name,
                err or "connection ended",
                delay,
                attempt,
            )
            self._wait(delay)
