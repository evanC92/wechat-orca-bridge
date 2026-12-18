from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from wechat_orca_bridge.cli import build_parser, main as cli_main
from wechat_orca_bridge.config import (
    FeishuBotConfig,
    FeishuConfig,
    FeishuUserRouteConfig,
    create_default_config,
)
from wechat_orca_bridge.feishu_client import (
    FeishuBotConnection,
    FeishuConfigError,
    LarkWsTransport,
)
from wechat_orca_bridge.feishu_service import (
    FeishuDispatchError,
    FeishuNotFoundError,
    FeishuNotifyDispatcher,
    FeishuService,
    validate_feishu_config,
)
from wechat_orca_bridge.http_api import start_http_server
from wechat_orca_bridge.orca_runner import OrcaTurnResult
from wechat_orca_bridge.state import StateStore


def _event(
    *,
    msg_id: str,
    event_id: str | None = None,
    chat_id: str = "oc_chat_1",
    chat_type: str = "p2p",
    message_type: str = "text",
    content: dict | None = None,
    text: str | None = None,
    mentions: list | None = None,
    open_id: str = "ou_owner",
    user_id: str = "uid_owner",
    union_id: str = "on_owner",
    sender_type: str = "user",
    create_time: str = "1765939200123",
    app_id: str = "cli_personal",
    thread_id: str | None = None,
    root_id: str | None = None,
    parent_id: str | None = None,
) -> dict:
    if content is None:
        content = {"text": text or ""}
    message: dict[str, Any] = {
        "message_id": msg_id,
        "create_time": create_time,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "message_type": message_type,
        "content": json.dumps(content, ensure_ascii=False),
    }
    if mentions is not None:
        message["mentions"] = mentions
    if thread_id is not None:
        message["thread_id"] = thread_id
    if root_id is not None:
        message["root_id"] = root_id
    if parent_id is not None:
        message["parent_id"] = parent_id
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id or f"evt_{msg_id}",
            "event_type": "im.message.receive_v1",
            "create_time": create_time,
            "app_id": app_id,
            "tenant_key": "tenant_1",
        },
        "event": {
            "sender": {
                "sender_id": {"open_id": open_id, "user_id": user_id, "union_id": union_id},
                "sender_type": sender_type,
                "tenant_key": "tenant_1",
            },
            "message": message,
        },
    }


class FakeFeishuConnection:
    def __init__(self, bot: FeishuBotConfig, connected: bool = True) -> None:
        self.bot = bot
        self.connected = connected


class RecordingOrca:
    def __init__(self) -> None:
        self.turns: list[dict] = []
        self.bots = [
            {"id": "b1", "name": "assistant", "agent": "claude", "paused": False},
            {"id": "b2", "name": "work", "agent": "antigravity", "paused": False},
            {"id": "b3", "name": "新Bot", "agent": "codex", "paused": False},
        ]
        self._lock = threading.Lock()

    def list_bots(self) -> list[dict]:
        return self.bots

    def run_turn(
        self,
        route,
        wechat_user_id: str,
        prompt: str,
        state: StateStore,
        *,
        wait_timeout_sec: int = 600,
    ) -> OrcaTurnResult:
        with self._lock:
            self.turns.append(
                {
                    "route": route,
                    "user": wechat_user_id,
                    "prompt": prompt,
                    "state": state,
                }
            )
            n = len(self.turns)
        return OrcaTurnResult(
            session_id=f"orca_session_id:sess-{n}",
            request_id=f"req-orca-{n}",
            status="done",
            reply_text=f"[{route.bot_name or route.name}] 回复{n}",
        )


def _make_bot(name: str, **kwargs) -> FeishuBotConfig:
    defaults = {"app_id": f"cli_{name}", "app_secret": f"secret-{name}"}
    defaults.update(kwargs)
    return FeishuBotConfig(name=name, **defaults)


def _make_cfg(tmp_path: Path, bots: list[FeishuBotConfig], **feishu_kwargs):
    cfg = create_default_config(data_dir=tmp_path / "data")
    cfg.allow_from = ["owner_wx"]
    feishu_kwargs.setdefault("enabled", True)
    cfg.feishu = FeishuConfig(bots=bots, **feishu_kwargs)
    return cfg


def _make_http_mock(
    png_plain: bytes = b"\x89PNG\r\n\x1a\n" + b"ok-image",
    *,
    thread_roots: dict[str, str] | None = None,
    fail_thread_reply_for: set[str] | None = None,
    fail_reply_for: set[str] | None = None,
):
    sent_messages: list[dict] = []
    token_requests: list[dict] = []
    bot_info_calls: list[str] = []
    app_open_ids = {"cli_personal": "ou_bot_personal", "cli_work": "ou_bot_work"}
    app_ids_by_token: dict[str, str] = {}
    roots = thread_roots or {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/open-apis/auth/v3/tenant_access_token/internal"):
            body = json.loads(request.content)
            token_requests.append(body)
            token = f"token-{body['app_id']}"
            app_ids_by_token[token] = body["app_id"]
            return httpx.Response(
                200,
                json={"code": 0, "msg": "ok", "tenant_access_token": token, "expire": 7200},
            )
        auth = request.headers.get("Authorization", "")
        token = auth[len("Bearer ") :] if auth.startswith("Bearer ") else ""
        app_id = app_ids_by_token.get(token, "")
        if path.endswith("/open-apis/bot/v3/info"):
            bot_info_calls.append(app_id)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "ok",
                    "bot": {"open_id": app_open_ids[app_id], "app_name": app_id},
                },
            )
        if path.endswith("/open-apis/im/v1/messages") and request.method == "GET":
            query = parse_qs(request.url.query.decode("utf-8"))
            thread_id = query.get("container_id", [""])[0]
            root_id = roots.get(thread_id)
            items = [{"message_id": root_id}] if root_id else []
            return httpx.Response(
                200,
                json={"code": 0, "msg": "success", "data": {"items": items, "has_more": False}},
            )
        if "/open-apis/im/v1/messages/" in path and path.endswith("/reply"):
            message_id = path.split("/messages/", 1)[1].rsplit("/reply", 1)[0]
            body = json.loads(request.content)
            if fail_reply_for and message_id in fail_reply_for:
                return httpx.Response(
                    400,
                    json={"code": 230001, "msg": "reply failed for test"},
                )
            if (
                fail_thread_reply_for
                and message_id in fail_thread_reply_for
                and body.get("reply_in_thread") is True
            ):
                return httpx.Response(
                    400,
                    json={"code": 230071, "msg": "group does not support reply in thread"},
                )
            sent_messages.append(
                {
                    "app_id": app_id,
                    "endpoint": "reply",
                    "message_id": message_id,
                    "reply_in_thread": body.get("reply_in_thread"),
                    "body": body,
                    "authorization": auth,
                    "path": path,
                }
            )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "success",
                    "data": {"message_id": f"om_sent_{len(sent_messages)}"},
                },
            )
        if path.endswith("/open-apis/im/v1/messages"):
            body = json.loads(request.content)
            query = parse_qs(request.url.query.decode("utf-8"))
            sent_messages.append(
                {
                    "app_id": app_id,
                    "endpoint": "send",
                    "receive_id_type": query.get("receive_id_type", [""])[0],
                    "body": body,
                    "authorization": auth,
                    "path": path,
                }
            )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "success",
                    "data": {"message_id": f"om_sent_{len(sent_messages)}"},
                },
            )
        if path.endswith("/messages/om_media_ok/resources/img_ok"):
            assert parse_qs(request.url.query.decode("utf-8")).get("type") == ["image"]
            return httpx.Response(200, content=png_plain, headers={"content-type": "image/png"})
        if path.endswith("/messages/om_media_fail/resources/file_fail"):
            return httpx.Response(400, json={"code": 234001, "msg": "file not found"})
        return httpx.Response(404, json={"code": 404, "msg": "not found"})

    return handler, sent_messages, token_requests, bot_info_calls


def _last_text(sent_messages: list[dict]) -> str:
    return json.loads(sent_messages[-1]["body"]["content"])["text"]


def test_feishu_service_end_to_end_ack_dedup_routing_and_commands(tmp_path: Path) -> None:
    png_plain = b"\x89PNG\r\n\x1a\n" + b"ok-image"
    handler, sent, token_requests, bot_info_calls = _make_http_mock(png_plain)

    personal = _make_bot(
        "personal",
        orca_bot="assistant",
        allow_users=["ou_owner", "ou_user2"],
        user_routes=[FeishuUserRouteConfig(userid="ou_user2", orca_bot="work")],
    )
    work = _make_bot(
        "work",
        orca_bot="work",
        agent="antigravity",
        allow_users=["ou_user2"],
    )
    cfg = _make_cfg(
        tmp_path,
        [personal, work],
        ack_message="已收到，测试中…",
        max_sends_per_minute=0,
        send_ack=True,
    )
    state = StateStore(tmp_path / "data" / "state.db")
    orca = RecordingOrca()
    http = httpx.Client(transport=httpx.MockTransport(handler))
    service = FeishuService(
        cfg,
        state,
        orca=orca,
        http_client=http,
        async_dispatch=False,
        sleep_fn=lambda _s: None,
    )
    conn_p = FakeFeishuConnection(personal)
    conn_w = FakeFeishuConnection(work)

    try:
        # 1. P2P message: quick ACK then final reply, both reply to the original message.
        event1 = _event(msg_id="om-1", text="查下日程")
        assert service._on_event(event1, conn_p) is True
        assert len(orca.turns) == 1
        turn = orca.turns[0]
        assert turn["route"].bot_name == "assistant"
        assert turn["user"] == "feishu:personal:ou_owner"
        assert "[Feishu Bridge 入站消息]" in turn["prompt"]
        assert "飞书用户 ID: ou_owner" in turn["prompt"]
        assert "/feishu/send" in turn["prompt"]
        assert "飞书" in turn["prompt"]
        assert "[用户内容]\n查下日程" in turn["prompt"]
        assert len(sent) == 2
        ack, final = sent
        assert ack["app_id"] == "cli_personal"
        assert ack["authorization"] == "Bearer token-cli_personal"
        assert ack["endpoint"] == "reply"
        assert ack["message_id"] == "om-1"
        assert ack["path"].endswith("/open-apis/im/v1/messages/om-1/reply")
        assert ack["reply_in_thread"] is False
        assert ack["body"]["msg_type"] == "text"
        assert json.loads(ack["body"]["content"]) == {"text": "已收到，测试中…"}
        assert final["endpoint"] == "reply"
        assert final["message_id"] == "om-1"
        assert final["reply_in_thread"] is False
        assert "[assistant] 回复1" in json.loads(final["body"]["content"])["text"]
        # Bot open_id is resolved once via bot/v3/info and cached.
        assert bot_info_calls == ["cli_personal"]

        # 2. Duplicate message_id is ignored.
        assert service._on_event(event1, conn_p) is False
        assert len(orca.turns) == 1
        assert len(sent) == 2

        # 3. Group @ mention matched by resolved bot open_id is stripped before routing.
        group_mentions = [
            {"key": "@_user_1", "name": "随便什么名字", "id": {"open_id": "ou_bot_personal"}}
        ]
        event2 = _event(
            msg_id="om-2",
            chat_id="oc_group_1",
            chat_type="group",
            content={"text": "@_user_1 帮我看下需求"},
            mentions=group_mentions,
        )
        assert service._on_event(event2, conn_p) is True
        assert len(orca.turns) == 2
        assert "[用户内容]\n帮我看下需求" in orca.turns[1]["prompt"]
        assert "@_user_1" not in orca.turns[1]["prompt"].split("[用户内容]\n", 1)[1].split("\n\n", 1)[0]
        # Group ACK and final reply both target the trigger message in the same thread.
        assert len(sent) == 4
        group_ack, group_final = sent[-2:]
        for item in (group_ack, group_final):
            assert item["endpoint"] == "reply"
            assert item["message_id"] == "om-2"
            assert item["path"].endswith("/open-apis/im/v1/messages/om-2/reply")
            assert item["reply_in_thread"] is True

        # 4. Group message without a bot mention is dropped.
        turns_before = len(orca.turns)
        sent_before = len(sent)
        assert (
            service._on_event(
                _event(
                    msg_id="om-3",
                    chat_id="oc_group_1",
                    chat_type="group",
                    text="群里随便聊聊",
                ),
                conn_p,
            )
            is False
        )
        assert len(orca.turns) == turns_before
        assert len(sent) == sent_before

        # 5. Per-sender user_routes override the bot binding.
        assert service._on_event(_event(msg_id="om-4", open_id="ou_user2", text="做需求分析"), conn_p) is True
        assert orca.turns[-1]["route"].bot_name == "work"
        assert orca.turns[-1]["user"] == "feishu:personal:ou_user2"
        assert "[用户内容]\n做需求分析" in orca.turns[-1]["prompt"]

        # 6. Explicit slash prefix overrides bot/sender binding.
        assert service._on_event(_event(msg_id="om-5", text="/work 帮我看"), conn_p) is True
        assert orca.turns[-1]["route"].name == "work"
        assert "[用户内容]\n帮我看" in orca.turns[-1]["prompt"]

        # 7. Second bot runs with its own token, binding, and session namespace.
        assert (
            service._on_event(
                _event(
                    msg_id="om-6",
                    chat_id="oc_work_chat",
                    open_id="ou_user2",
                    text="直接消息",
                    app_id="cli_work",
                ),
                conn_w,
            )
            is True
        )
        assert orca.turns[-1]["route"].bot_name == "work"
        assert orca.turns[-1]["user"] == "feishu:work:ou_user2"
        assert sent[-1]["app_id"] == "cli_work"
        assert sent[-1]["authorization"] == "Bearer token-cli_work"
        assert sent[-1]["endpoint"] == "reply"
        assert sent[-1]["message_id"] == "om-6"
        assert sent[-1]["reply_in_thread"] is False

        # 8. Unauthorized sender is dropped on the allow_users-restricted bot.
        turns_before = len(orca.turns)
        sent_before = len(sent)
        assert (
            service._on_event(
                _event(msg_id="om-7", open_id="ou_owner", text="未授权", app_id="cli_work"),
                conn_w,
            )
            is False
        )
        assert len(orca.turns) == turns_before
        assert len(sent) == sent_before

        # 9. Built-in commands: /help skips ACK and does not wake Orca.
        sent_before = len(sent)
        assert service._on_event(_event(msg_id="om-help", text="/help"), conn_p) is True
        assert len(orca.turns) == turns_before
        assert len(sent) == sent_before + 1
        assert sent[-1]["endpoint"] == "reply"
        assert sent[-1]["message_id"] == "om-help"
        help_text = _last_text(sent)
        assert "/assistant" in help_text
        assert "【已配置路由】" in help_text

        sent_before = len(sent)
        assert service._on_event(_event(msg_id="om-status", text="/status"), conn_p) is True
        assert len(orca.turns) == turns_before
        assert len(sent) == sent_before + 1
        status_text = _last_text(sent)
        assert "当前飞书用户: feishu:personal:ou_owner" in status_text
        assert "cli_personal" in status_text

        # 10. /new clears the bound route session under the Feishu session key.
        state.set_route_session("default", "feishu:personal:ou_owner", "orca_session_id:old")
        assert service._on_event(_event(msg_id="om-new", text="/new"), conn_p) is True
        assert state.get_route_session("default", "feishu:personal:ou_owner") is None
        assert "已清除缓存会话" in _last_text(sent)

        # 11. Media download failure degrades gracefully (ACK + failure notice, no Orca).
        turns_before = len(orca.turns)
        sent_before = len(sent)
        fail_event = _event(
            msg_id="om_media_fail",
            message_type="image",
            content={"image_key": "file_fail"},
        )
        assert service._on_event(fail_event, conn_p) is True
        assert len(orca.turns) == turns_before
        assert len(sent) == sent_before + 2
        assert "附件下载失败" in _last_text(sent)

        # 12. Media download success saves to inbox and passes path to Orca.
        turns_before = len(orca.turns)
        ok_event = _event(
            msg_id="om_media_ok",
            message_type="image",
            content={"image_key": "img_ok"},
        )
        assert service._on_event(ok_event, conn_p) is True
        assert len(orca.turns) == turns_before + 1
        media_prompt = orca.turns[-1]["prompt"]
        assert "[已保存的本地附件]" in media_prompt
        assert "[已解密保存的本地附件]" not in media_prompt
        saved_paths = list((tmp_path / "data" / "inbox").rglob("om_media_ok_image.png"))
        assert len(saved_paths) == 1
        assert saved_paths[0].read_bytes() == png_plain
        assert str(saved_paths[0]) in media_prompt
        assert any(req["app_id"] == "cli_personal" for req in token_requests)
    finally:
        service.shutdown()
        http.close()
        state.close()


def test_feishu_async_quick_ack_and_concurrency(tmp_path: Path) -> None:
    class BlockingOrca(RecordingOrca):
        def __init__(self) -> None:
            super().__init__()
            self.gate = threading.Event()
            self.started = threading.Event()

        def run_turn(self, route, wechat_user_id, prompt, state, *, wait_timeout_sec=600):
            self.started.set()
            assert self.gate.wait(5.0)
            return super().run_turn(
                route, wechat_user_id, prompt, state, wait_timeout_sec=wait_timeout_sec
            )

    handler, sent, _token_requests, _bot_info = _make_http_mock()
    bot = _make_bot("personal", orca_bot="assistant", bot_open_id="ou_bot_personal")
    cfg = _make_cfg(tmp_path, [bot], max_sends_per_minute=0)
    state = StateStore(tmp_path / "data" / "state.db")
    orca = BlockingOrca()
    http = httpx.Client(transport=httpx.MockTransport(handler))
    service = FeishuService(cfg, state, orca=orca, http_client=http, async_dispatch=True)
    conn = FakeFeishuConnection(bot)
    try:
        event = _event(msg_id="om-async", text="长时间任务")
        started = time.monotonic()
        assert service._on_event(event, conn) is True
        # Event handler returns immediately after queueing background work.
        assert time.monotonic() - started < 1.0
        assert orca.started.wait(2.0)
        # Quick ACK is sent before the Orca turn finishes.
        assert len(sent) == 1
        assert sent[0]["endpoint"] == "reply"
        assert sent[0]["message_id"] == "om-async"
        assert sent[0]["reply_in_thread"] is False
        assert json.loads(sent[0]["body"]["content"])["text"] == "已收到，正在处理…"
        orca.gate.set()
        deadline = time.monotonic() + 3.0
        while len(sent) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(sent) == 2
        assert sent[1]["endpoint"] == "reply"
        assert sent[1]["message_id"] == "om-async"
        assert "[assistant] 回复1" in _last_text(sent)
    finally:
        orca.gate.set()
        service.shutdown()
        http.close()
        state.close()


def test_feishu_group_reply_thread_targets_and_long_chunking(tmp_path: Path) -> None:
    class LongReplyOrca(RecordingOrca):
        def run_turn(self, route, wechat_user_id, prompt, state, *, wait_timeout_sec=600):
            result = super().run_turn(
                route, wechat_user_id, prompt, state, wait_timeout_sec=wait_timeout_sec
            )
            return OrcaTurnResult(
                session_id=result.session_id,
                request_id=result.request_id,
                status="done",
                reply_text="abcdefghij" * 3,
            )

    handler, sent, _token_requests, _bot_info = _make_http_mock(
        thread_roots={"omt_lookup": "om_resolved_root"}
    )
    bot = _make_bot("personal", orca_bot="assistant", bot_open_id="ou_bot_personal")
    cfg = _make_cfg(
        tmp_path,
        [bot],
        max_sends_per_minute=0,
        send_ack=True,
        ack_message="收到",
        text_chunk_limit=8,
    )
    state = StateStore(tmp_path / "data" / "state.db")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    service = FeishuService(
        cfg, state, orca=LongReplyOrca(), http_client=http, async_dispatch=False
    )
    conn = FakeFeishuConnection(bot)
    mentions = [{"key": "@_user_1", "name": "bot", "id": {"open_id": "ou_bot_personal"}}]
    try:
        # Existing thread: anchor to root_id; ACK and all final chunks stay in the same thread.
        event = _event(
            msg_id="om-thread-child",
            chat_id="oc_group",
            chat_type="group",
            content={"text": "@_user_1 帮我看下"},
            mentions=mentions,
            thread_id="omt_1",
            root_id="om_root_1",
            parent_id="om_parent_1",
        )
        assert service._on_event(event, conn) is True
        assert len(sent) == 5  # 1 ACK + 4 chunks of 30 chars at limit 8
        assert all(
            item["endpoint"] == "reply"
            and item["message_id"] == "om_root_1"
            and item["reply_in_thread"] is True
            for item in sent
        )
        assert json.loads(sent[0]["body"]["content"])["text"] == "收到"
        assert "".join(
            json.loads(item["body"]["content"])["text"] for item in sent[1:]
        ) == "abcdefghij" * 3

        # thread_id without root_id/parent_id resolves the thread root via API.
        sent.clear()
        lookup_event = _event(
            msg_id="om-thread-lookup",
            chat_id="oc_group",
            chat_type="group",
            content={"text": "@_user_1 继续"},
            mentions=mentions,
            thread_id="omt_lookup",
        )
        assert service._on_event(lookup_event, conn) is True
        assert sent
        assert all(
            item["endpoint"] == "reply"
            and item["message_id"] == "om_resolved_root"
            and item["reply_in_thread"] is True
            for item in sent
        )

        # parent_id is used when root_id is absent.
        sent.clear()
        parent_event = _event(
            msg_id="om-thread-parent",
            chat_id="oc_group",
            chat_type="group",
            content={"text": "@_user_1 继续"},
            mentions=mentions,
            thread_id="omt_1",
            parent_id="om_parent_only",
        )
        assert service._on_event(parent_event, conn) is True
        assert sent
        assert all(
            item["endpoint"] == "reply"
            and item["message_id"] == "om_parent_only"
            and item["reply_in_thread"] is True
            for item in sent
        )
    finally:
        service.shutdown()
        http.close()
        state.close()


def test_feishu_reply_fallback_logs_and_delivers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    handler, sent, _token_requests, _bot_info = _make_http_mock(
        fail_thread_reply_for={"om-thread-fallback"},
        fail_reply_for={"om-reply-fallback"},
    )
    bot = _make_bot("personal", orca_bot="assistant", bot_open_id="ou_bot_personal")
    cfg = _make_cfg(
        tmp_path,
        [bot],
        max_sends_per_minute=0,
        send_ack=True,
        ack_message="收到",
    )
    state = StateStore(tmp_path / "data" / "state.db")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    service = FeishuService(
        cfg, state, orca=RecordingOrca(), http_client=http, async_dispatch=False
    )
    conn = FakeFeishuConnection(bot)
    mentions = [{"key": "@_user_1", "name": "bot", "id": {"open_id": "ou_bot_personal"}}]
    try:
        # 230071: retry without reply_in_thread per official docs.
        with caplog.at_level(logging.WARNING):
            event = _event(
                msg_id="om-thread-fallback",
                chat_id="oc_group",
                chat_type="group",
                content={"text": "@_user_1 看下"},
                mentions=mentions,
            )
            assert service._on_event(event, conn) is True
        assert len(sent) == 2
        assert all(
            item["endpoint"] == "reply"
            and item["message_id"] == "om-thread-fallback"
            and item["reply_in_thread"] is False
            for item in sent
        )
        assert "230071" in caplog.text
        assert "non-thread reply" in caplog.text

        # Generic reply API failure falls back to a direct chat send (not silently lost).
        caplog.clear()
        sent.clear()
        with caplog.at_level(logging.ERROR):
            assert service._on_event(_event(msg_id="om-reply-fallback", text="/help"), conn) is True
        assert len(sent) == 1
        fallback = sent[0]
        assert fallback["endpoint"] == "send"
        assert fallback["receive_id_type"] == "chat_id"
        assert fallback["body"]["receive_id"] == "oc_chat_1"
        assert "/assistant" in json.loads(fallback["body"]["content"])["text"]
        assert "230001" in caplog.text
        assert "falling back to direct send" in caplog.text
    finally:
        service.shutdown()
        http.close()
        state.close()


def test_feishu_proactive_push_rate_limit_and_errors(tmp_path: Path) -> None:
    handler, sent, _token_requests, _bot_info = _make_http_mock()
    bot = _make_bot("personal", orca_bot="assistant", bot_open_id="ou_bot_personal")
    clock = [0.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return clock[0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock[0] += sec

    cfg = _make_cfg(tmp_path, [bot], max_sends_per_minute=1)
    state = StateStore(tmp_path / "data" / "state.db")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    service = FeishuService(
        cfg,
        state,
        orca=RecordingOrca(),
        http_client=http,
        async_dispatch=False,
        monotonic_fn=fake_clock,
        sleep_fn=fake_sleep,
    )
    try:
        res = service.send_proactive(
            bot_name="personal",
            to="oc_group_1",
            chat_type="group",
            text="日报：全部完成",
        )
        assert res["ok"] is True
        assert res["bot"] == "personal"
        assert res["to"] == "oc_group_1"
        assert res["receive_id_type"] == "chat_id"
        assert res["sent_count"] == 1
        assert res["message_ids"] == ["om_sent_1"]
        req = sent[-1]
        assert req["receive_id_type"] == "chat_id"
        assert req["body"]["receive_id"] == "oc_group_1"
        assert req["body"]["msg_type"] == "text"
        assert json.loads(req["body"]["content"]) == {"text": "日报：全部完成"}

        # Default chat_type derives open_id from an ou_ target.
        res_open = service.send_proactive(bot_name="personal", to="ou_owner", text="单聊推送")
        assert res_open["receive_id_type"] == "open_id"
        assert sent[-1]["receive_id_type"] == "open_id"
        assert sent[-1]["body"]["receive_id"] == "ou_owner"

        # Same-target send within the same minute sleeps for the sliding window.
        service.send_proactive(bot_name="personal", to="oc_group_1", chat_type="chat_id", text="第二条")
        assert len(sleeps) == 1
        assert sleeps[0] > 59.0

        with pytest.raises(FeishuNotFoundError):
            service.send_proactive(bot_name="nope", to="ou_owner", text="x")
        with pytest.raises(ValueError):
            service.send_proactive(bot_name="personal", to="ou_owner", chat_type="channel", text="x")
        with pytest.raises(ValueError):
            service.send_proactive(bot_name="personal", to="", text="x")
        with pytest.raises(ValueError):
            service.send_proactive(bot_name="personal", to="ou_owner", text="")
    finally:
        service.shutdown()
        http.close()
        state.close()


def test_http_feishu_send_endpoint_health_and_compat(tmp_path: Path) -> None:
    handler, sent, _token_requests, _bot_info = _make_http_mock()
    personal = _make_bot("personal", orca_bot="assistant", bot_open_id="ou_bot_personal")
    work = _make_bot("work", orca_bot="work", bot_open_id="ou_bot_work")
    cfg = _make_cfg(tmp_path, [personal, work], max_sends_per_minute=0)
    cfg.http_api.host = "127.0.0.1"
    cfg.http_api.port = 0
    cfg.http_api.bearer_token = "feishu-bearer-token"
    state = StateStore(tmp_path / "data" / "state.db")
    http_mock = httpx.Client(transport=httpx.MockTransport(handler))
    service = FeishuService(
        cfg,
        state,
        orca=RecordingOrca(),
        http_client=http_mock,
        async_dispatch=False,
    )
    service._connections[personal.name] = FakeFeishuConnection(personal)  # type: ignore[assignment]
    dispatcher = FeishuNotifyDispatcher(service)
    server, _thread = start_http_server(cfg, None, None, feishu_dispatcher=dispatcher)
    base = f"http://127.0.0.1:{server.server_port}"
    headers = {"Authorization": "Bearer feishu-bearer-token"}
    try:
        with httpx.Client() as http:
            unauth = http.post(
                f"{base}/feishu/send", json={"bot": "personal", "to": "ou_1", "text": "hi"}
            )
            assert unauth.status_code == 401

            health = http.get(f"{base}/health")
            assert health.status_code == 200
            hbody = health.json()
            assert hbody["ok"] is True
            assert hbody["feishu_bots"] == ["personal", "work"]
            assert hbody["feishu_connected_bots"] == ["personal"]

            # Existing endpoints keep their behaviour when their dispatchers are absent.
            assert http.post(f"{base}/send", headers=headers, json={"text": "hi"}).status_code == 503
            assert http.post(f"{base}/wecom/send", headers=headers, json={"text": "hi"}).status_code == 404

            ok = http.post(
                f"{base}/feishu/send",
                headers=headers,
                json={"bot": "personal", "to": "ou_owner", "chat_type": "p2p", "text": "推送测试"},
            )
            assert ok.status_code == 200
            body = ok.json()
            assert body["ok"] is True
            assert body["bot"] == "personal"
            assert body["to"] == "ou_owner"
            assert body["receive_id_type"] == "open_id"
            assert sent[-1]["receive_id_type"] == "open_id"
            assert sent[-1]["body"]["receive_id"] == "ou_owner"
            assert json.loads(sent[-1]["body"]["content"]) == {"text": "推送测试"}

            ok_group = http.post(
                f"{base}/feishu/send",
                headers=headers,
                json={"bot": "work", "chat_id": "oc_group_1", "chat_type": "group", "text": "群推送"},
            )
            assert ok_group.status_code == 200
            assert ok_group.json()["receive_id_type"] == "chat_id"
            assert sent[-1]["app_id"] == "cli_work"
            assert sent[-1]["body"]["receive_id"] == "oc_group_1"

            unknown = http.post(
                f"{base}/feishu/send",
                headers=headers,
                json={"bot": "nope", "to": "ou_1", "text": "hi"},
            )
            assert unknown.status_code == 404
            bad_type = http.post(
                f"{base}/feishu/send",
                headers=headers,
                json={"bot": "personal", "to": "ou_1", "chat_type": "channel", "text": "hi"},
            )
            assert bad_type.status_code == 400
            empty = http.post(
                f"{base}/feishu/send",
                headers=headers,
                json={"bot": "personal", "to": "ou_1", "text": ""},
            )
            assert empty.status_code == 400
            file_push = http.post(
                f"{base}/feishu/send",
                headers=headers,
                json={"bot": "personal", "to": "ou_1", "text": "hi", "file_path": "/tmp/a.bin"},
            )
            assert file_push.status_code == 400
            assert file_push.json()["error"] == "file_push_not_supported_for_feishu"
    finally:
        server.shutdown()
        server.server_close()
        service.shutdown()
        http_mock.close()
        state.close()


class FakeTransport:
    def __init__(
        self,
        *,
        on_run: Callable[[Callable[[dict[str, Any]], None], Callable[[], None] | None], None] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._on_run = on_run
        self._error = error
        self.closed = False
        self.run_count = 0

    def run(self, on_event, on_connected=None) -> None:
        self.run_count += 1
        if self._on_run is not None:
            self._on_run(on_event, on_connected)
        if self._error is not None:
            raise self._error

    def close(self) -> None:
        self.closed = True


def test_feishu_connection_reconnect_backoff_and_event_delivery() -> None:
    bot = FeishuBotConfig(name="personal", app_id="cli_p", app_secret="super-secret-value")
    cfg = FeishuConfig(
        enabled=True,
        bots=[bot],
        reconnect_base_delay_sec=2.0,
        reconnect_max_delay_sec=10.0,
    )

    # Exponential backoff: 2, 4, 8.
    delays: list[float] = []
    holder: dict[str, FeishuBotConnection] = {}
    calls = 0

    def failing_factory(_bot, _cfg):
        nonlocal calls
        calls += 1
        return FakeTransport(error=ConnectionError("ws closed"))

    def wait_fn(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= 3:
            holder["conn"].stop()

    conn = FeishuBotConnection(bot, cfg, transport_factory=failing_factory, wait_fn=wait_fn)
    holder["conn"] = conn
    conn.run_forever()
    assert calls == 3
    assert delays == [2.0, 4.0, 8.0]

    # After a successful connect the backoff resets to the base delay.
    reset_delays: list[float] = []
    reset_holder: dict[str, FeishuBotConnection] = {}
    transports = [
        FakeTransport(error=ConnectionError("never connected")),
        FakeTransport(
            on_run=lambda _on_event, on_connected: on_connected() if on_connected else None,
            error=ConnectionError("dropped after connect"),
        ),
    ]
    index = [0]

    def reset_factory(_bot, _cfg):
        t = transports[index[0]]
        index[0] += 1
        return t

    def reset_wait(delay: float) -> None:
        reset_delays.append(delay)
        if len(reset_delays) >= 2:
            reset_holder["conn"].stop()

    reset_conn = FeishuBotConnection(
        bot, cfg, transport_factory=reset_factory, wait_fn=reset_wait
    )
    reset_holder["conn"] = reset_conn
    reset_conn.run_forever()
    assert reset_delays == [2.0, 2.0]

    # Events are forwarded with the owning connection; connected flag tracks the active session.
    events: list[tuple[dict, str]] = []
    done = threading.Event()
    connected_seen = threading.Event()

    def delivering_run(on_event, on_connected) -> None:
        if on_connected:
            on_connected()
        if conn_holder["conn"].connected:
            connected_seen.set()
        on_event({"hello": "world"})
        done.set()

    def delivering_factory(_bot, _cfg):
        return FakeTransport(on_run=delivering_run)

    conn_holder: dict[str, FeishuBotConnection] = {}

    def on_event(payload: dict, connection: FeishuBotConnection) -> None:
        events.append((payload, connection.bot.name))
        connection.stop()

    deliver_conn = FeishuBotConnection(
        bot,
        cfg,
        on_event=on_event,
        transport_factory=delivering_factory,
        wait_fn=lambda _d: None,
    )
    conn_holder["conn"] = deliver_conn
    thread = threading.Thread(target=deliver_conn.run_forever, daemon=True)
    thread.start()
    try:
        assert done.wait(2.0)
        assert connected_seen.wait(2.0)
    finally:
        deliver_conn.stop()
        thread.join(timeout=2.0)
    assert events == [({"hello": "world"}, "personal")]


def test_feishu_connection_config_error_and_secret_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_SUCH_FEISHU_SECRET", raising=False)
    bad_bot = FeishuBotConfig(
        name="bad",
        app_id="cli_bad",
        app_secret="",
        app_secret_env="NO_SUCH_FEISHU_SECRET",
        orca_bot="assistant",
    )
    cfg = FeishuConfig(enabled=True, bots=[bad_bot])
    factory_called = [0]

    def factory(_bot, _cfg):
        factory_called[0] += 1
        return FakeTransport()

    delays: list[float] = []
    conn = FeishuBotConnection(
        bad_bot,
        cfg,
        transport_factory=factory,
        wait_fn=lambda d: delays.append(d),
    )
    # Config errors stop the loop immediately without reconnecting or leaking secrets.
    conn.run_forever()
    assert factory_called[0] == 0
    assert delays == []
    with pytest.raises(FeishuConfigError) as exc_info:
        conn._run_session()
    message = str(exc_info.value)
    assert "app_secret" in message
    assert "NO_SUCH_FEISHU_SECRET" in message  # env var *name* only; no value exists

    secret_bot = FeishuBotConfig(name="ok", app_id="cli_ok", app_secret="super-secret-value")
    ok_cfg = FeishuConfig(enabled=True, bots=[secret_bot])

    class FailingTransport(FakeTransport):
        def run(self, on_event, on_connected=None) -> None:
            raise ConnectionError("handshake failed")

    ok_conn = FeishuBotConnection(
        secret_bot,
        ok_cfg,
        transport_factory=lambda _b, _c: FailingTransport(),
    )
    with pytest.raises(ConnectionError) as err_info:
        ok_conn._run_session()
    assert "super-secret-value" not in str(err_info.value)


def _make_proto_frame(headers: dict[str, str], payload: bytes, *, service: int = 42):
    from lark_oapi.ws.enum import FrameType
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    frame = Frame()
    frame.SeqID = 0
    frame.LogID = 0
    frame.service = service
    frame.method = FrameType.DATA.value
    for key, value in headers.items():
        header = frame.headers.add()
        header.key = key
        header.value = value
    frame.payload = payload
    return frame


class FakeWsConnection:
    def __init__(self, incoming: list[bytes] | None = None) -> None:
        import queue

        self.sent: list[bytes] = []
        self.incoming: queue.Queue[bytes] = queue.Queue()
        for item in incoming or []:
            self.incoming.put(item)
        self.closed = False

    def send(self, data: bytes) -> None:
        if self.closed:
            raise ConnectionError("closed")
        self.sent.append(data)

    def recv(self, timeout: float | None = None) -> bytes:
        import queue

        if self.closed:
            raise ConnectionError("closed")
        try:
            return self.incoming.get(timeout=timeout if timeout is not None else 0.05)
        except queue.Empty:
            raise TimeoutError from None

    def close(self) -> None:
        self.closed = True


def test_feishu_lark_ws_transport_endpoint_and_protobuf_frames() -> None:
    from lark_oapi.ws.enum import FrameType, MessageType
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    bot = FeishuBotConfig(name="personal", app_id="cli_p", app_secret="secret-p")
    cfg = FeishuConfig(
        enabled=True,
        bots=[bot],
        base_url="https://open.feishu.test",
        heartbeat_interval_sec=30.0,
        recv_timeout_sec=0.05,
    )
    event_payload = _event(msg_id="om-ws", text="来自长连接")
    payload_bytes = json.dumps(event_payload, ensure_ascii=False).encode("utf-8")
    half = len(payload_bytes) // 2

    # Two chunks arriving out of order must be combined before dispatch.
    frame_part1 = _make_proto_frame(
        {
            "type": MessageType.EVENT.value,
            "message_id": "msg-ws-1",
            "sum": "2",
            "seq": "1",
            "trace_id": "trace-1",
        },
        payload_bytes[half:],
    )
    frame_part0 = _make_proto_frame(
        {
            "type": MessageType.EVENT.value,
            "message_id": "msg-ws-1",
            "sum": "2",
            "seq": "0",
            "trace_id": "trace-1",
        },
        payload_bytes[:half],
    )
    ws_conn = FakeWsConnection(
        [frame_part1.SerializeToString(), frame_part0.SerializeToString()]
    )

    endpoint_requests: list[dict] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/callback/ws/endpoint"
        body = json.loads(request.content)
        endpoint_requests.append({"body": body, "locale": request.headers.get("locale")})
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {
                    "URL": "wss://ws.feishu.test/ws?device_id=dev-1&service_id=42",
                    "ClientConfig": {"PingInterval": 15},
                },
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(http_handler))
    connect_args: list[tuple[str, float]] = []

    def connect_fn(url: str, timeout: float):
        connect_args.append((url, timeout))
        return ws_conn

    transport = LarkWsTransport(bot, cfg, http_client=http, connect_fn=connect_fn)

    # Endpoint discovery sends the documented payload and learns ping config.
    url, conf = transport._discover_endpoint()
    assert url == "wss://ws.feishu.test/ws?device_id=dev-1&service_id=42"
    assert conf == {"PingInterval": 15}
    assert endpoint_requests[0]["body"] == {"AppID": "cli_p", "AppSecret": "secret-p"}
    assert endpoint_requests[0]["locale"] == "zh"

    # Control frames: PONG updates ping interval; PING is ignored.
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame as FrameCls

    pong = FrameCls()
    pong.method = FrameType.CONTROL.value
    header = pong.headers.add()
    header.key = "type"
    header.value = MessageType.PONG.value
    pong.payload = json.dumps({"ClientConfig": {"PingInterval": 20}}).encode("utf-8")
    transport._handle_control_frame(pong)
    assert transport._ping_interval == 20.0

    ping = transport._build_ping_frame()
    ping_headers = {h.key: h.value for h in ping.headers}
    assert ping_headers["type"] == MessageType.PING.value
    assert ping.method == FrameType.CONTROL.value
    transport._service_id = "42"
    assert transport._build_ping_frame().service == 42

    events: list[dict] = []
    event_seen = threading.Event()

    def on_event(payload: dict) -> None:
        events.append(payload)
        event_seen.set()

    thread = threading.Thread(target=transport.run, args=(on_event,), daemon=True)
    thread.start()
    try:
        assert event_seen.wait(2.0)
        deadline = time.monotonic() + 2.0
        while not ws_conn.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert connect_args == [("wss://ws.feishu.test/ws?device_id=dev-1&service_id=42", 10.0)]
        assert len(events) == 1
        assert events[0]["event"]["message"]["message_id"] == "om-ws"
        assert events[0]["event"]["message"]["content"] == json.dumps(
            {"text": "来自长连接"}, ensure_ascii=False
        )
        assert transport._service_id == "42"
        assert transport._conn_id == "dev-1"
        # One ack frame for the combined event, carrying {"code": 200}.
        assert ws_conn.sent
        ack_frame = Frame()
        ack_frame.ParseFromString(ws_conn.sent[0])
        ack_headers = {h.key: h.value for h in ack_frame.headers}
        assert ack_headers["message_id"] == "msg-ws-1"
        assert json.loads(ack_frame.payload.decode("utf-8")) == {"code": 200}
    finally:
        transport.close()
        thread.join(timeout=2.0)
        http.close()

    assert ws_conn.closed is True


def test_feishu_lark_ws_transport_config_error_without_secret_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISSING_FEISHU_SECRET_ENV", raising=False)
    bot = FeishuBotConfig(
        name="personal",
        app_id="cli_p",
        app_secret="",
        app_secret_env="MISSING_FEISHU_SECRET_ENV",
    )
    cfg = FeishuConfig(enabled=True, bots=[bot], base_url="https://open.feishu.test")
    transport = LarkWsTransport(bot, cfg)
    with pytest.raises(FeishuConfigError) as exc_info:
        transport._discover_endpoint()
    assert "MISSING_FEISHU_SECRET_ENV" in str(exc_info.value)

    secret_bot = FeishuBotConfig(name="p2", app_id="cli_p2", app_secret="super-secret-value")

    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": 10003, "msg": "invalid app_secret"})

    http = httpx.Client(transport=httpx.MockTransport(failing_handler))
    try:
        t2 = LarkWsTransport(secret_bot, cfg, http_client=http)
        with pytest.raises(Exception) as err_info:
            t2._discover_endpoint()
        assert "super-secret-value" not in str(err_info.value)
    finally:
        http.close()


def test_validate_feishu_config_errors_without_secret_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NO_SUCH_ENV_XYZ", raising=False)
    cfg = create_default_config(data_dir=tmp_path / "data")
    errors, _ = validate_feishu_config(cfg)
    assert any("未配置飞书机器人" in e for e in errors)

    bot_missing = FeishuBotConfig(
        name="missing",
        app_id="cli_x",
        app_secret="",
        app_secret_env="NO_SUCH_ENV_XYZ",
        orca_bot="assistant",
    )
    bot_dup = FeishuBotConfig(
        name="missing",
        app_id="",
        app_secret="hidden-secret-value",
        orca_bot="assistant",
    )
    cfg.feishu = FeishuConfig(enabled=True, bots=[bot_missing, bot_dup])
    errors, warnings = validate_feishu_config(cfg)
    assert any("名称重复" in e for e in errors)
    assert any("缺少 App ID" in e for e in errors)
    assert any("缺少 App Secret" in e and "NO_SUCH_ENV_XYZ" in e for e in errors)
    assert "hidden-secret-value" not in " ".join(errors + warnings)

    state = StateStore(tmp_path / "data" / "state.db")
    service = FeishuService(cfg, state, orca=RecordingOrca(), async_dispatch=False)
    try:
        with pytest.raises(FeishuConfigError):
            service.start_connections()
    finally:
        service.shutdown()
        state.close()


def test_cli_feishu_check_masks_secret_and_parser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for key in list(__import__("os").environ):
        if key.startswith("FEISHU_"):
            monkeypatch.delenv(key, raising=False)
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WECHAT_ORCA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("WECHAT_ORCA_DATA_DIR", str(data_dir))
    cfg_path = tmp_path / "feishu.toml"
    cfg_path.write_text(
        """
[feishu]
enabled = true

[[feishu.bots]]
name = "personal"
app_id = "cli_personal"
app_secret_env = "CLI_FEISHU_SECRET"
orca_bot = "assistant"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CLI_FEISHU_SECRET", "very-secret-feishu-value")

    assert cli_main(["feishu-check", "--config", str(cfg_path), "--json"]) == 0
    out = capsys.readouterr().out
    assert "very-secret-feishu-value" not in out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["enabled"] is True
    assert payload["base_url"] == "https://open.feishu.cn"
    assert payload["bots"][0]["name"] == "personal"
    assert payload["bots"][0]["app_id"] == "cli_personal"
    assert payload["bots"][0]["secret_configured"] is True
    assert payload["bots"][0]["secret_source"] == "env:CLI_FEISHU_SECRET"
    assert payload["errors"] == []

    # Human-readable output never prints the secret value.
    assert cli_main(["feishu-check", "--config", str(cfg_path)]) == 0
    human = capsys.readouterr()
    assert "=== 飞书自建应用机器人配置检查 ===" in human.out
    assert "✅ 配置检查通过（未连接真实飞书）" in human.out
    assert "personal" in human.out
    assert "very-secret-feishu-value" not in human.out + human.err

    # --check-orca queries local Orca bots and warns about unknown bindings.
    class FakeOrca:
        def list_bots(self) -> list[dict]:
            return [{"name": "work"}]

    monkeypatch.setattr("wechat_orca_bridge.cli.OrcaRunner", lambda: FakeOrca())
    assert cli_main(["feishu-check", "--config", str(cfg_path), "--json", "--check-orca"]) == 0
    orca_out = json.loads(capsys.readouterr().out)
    assert orca_out["orca_bots"] == ["work"]
    assert any("未出现在" in w and "assistant" in w for w in orca_out["warnings"])

    # Missing secret makes check fail cleanly.
    monkeypatch.delenv("CLI_FEISHU_SECRET", raising=False)
    assert cli_main(["feishu-check", "--config", str(cfg_path), "--json"]) == 1
    err_out = capsys.readouterr().out
    assert "very-secret-feishu-value" not in err_out
    err_payload = json.loads(err_out)
    assert err_payload["ok"] is False
    assert err_payload["bots"][0]["secret_configured"] is False
    assert any("Secret" in e for e in err_payload["errors"])

    # Missing explicit config file fails without creating it.
    missing = tmp_path / "missing.toml"
    assert cli_main(["feishu-check", "--config", str(missing)]) == 1
    assert not missing.exists()
    assert cli_main(["feishu-run", "--config", str(missing)]) == 1
    assert not missing.exists()

    args = build_parser().parse_args(
        ["feishu-run", "--config", str(cfg_path), "-v", "--no-http"]
    )
    assert args.command == "feishu-run"
    assert args.verbose is True
    assert args.no_http is True
    assert args.config == str(cfg_path)

    check_args = build_parser().parse_args(
        ["feishu-check", "--config", str(cfg_path), "--json", "--check-orca"]
    )
    assert check_args.command == "feishu-check"
    assert check_args.json is True
    assert check_args.check_orca is True
