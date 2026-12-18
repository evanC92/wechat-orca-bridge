from __future__ import annotations

import base64
import json
import queue
import threading
import time
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from wechat_orca_bridge.cli import build_parser, main as cli_main
from wechat_orca_bridge.config import (
    WeComBotConfig,
    WeComConfig,
    WeComUserRouteConfig,
    create_default_config,
    load_or_init_config,
)
from wechat_orca_bridge.http_api import start_http_server
from wechat_orca_bridge.orca_runner import OrcaTurnResult
from wechat_orca_bridge.router import (
    build_agent_prompt,
    resolve_wecom_binding,
    resolve_wecom_inbound_route,
)
from wechat_orca_bridge.state import StateStore
from wechat_orca_bridge.wecom_client import (
    WeComBotConnection,
    WeComSubscribeError,
)
from wechat_orca_bridge.wecom_service import (
    WeComDispatchError,
    WeComNotFoundError,
    WeComNotifyDispatcher,
    WeComService,
    validate_wecom_config,
)
from wechat_orca_bridge.wecom_protocol import parse_msg_callback


def _aes_256_cbc_encrypt(plaintext: bytes, key: bytes) -> bytes:
    pad_len = 32 - (len(plaintext) % 32)
    padded = plaintext + bytes([pad_len]) * pad_len
    cipher = Cipher(algorithms.AES(key), modes.CBC(key[:16]))
    encryptor = cipher.encryptor()
    return encryptor.update(padded) + encryptor.finalize()


class FakeConnection:
    def __init__(self, bot: WeComBotConfig, connected: bool = True) -> None:
        self.bot = bot
        self.connected = connected
        self.frames: list[dict] = []
        self._lock = threading.Lock()

    def send_frame(self, payload: dict) -> bool:
        if not self.connected:
            return False
        with self._lock:
            self.frames.append(payload)
        return True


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


def _make_bot(name: str, **kwargs) -> WeComBotConfig:
    defaults = {"bot_id": f"bot-{name}", "secret": f"secret-{name}"}
    defaults.update(kwargs)
    return WeComBotConfig(name=name, **defaults)


def _make_cfg(tmp_path: Path, bots: list[WeComBotConfig], **wecom_kwargs):
    cfg = create_default_config(data_dir=tmp_path / "data")
    cfg.allow_from = ["owner_wx"]
    wecom_kwargs.setdefault("enabled", True)
    cfg.wecom = WeComConfig(bots=bots, **wecom_kwargs)
    return cfg


def _msg_frame(
    *,
    bot_id: str,
    userid: str,
    text: str,
    msgid: str,
    req_id: str,
    chattype: str = "single",
    chatid: str | None = None,
) -> dict:
    body: dict = {
        "msgid": msgid,
        "aibotid": bot_id,
        "from": {"userid": userid},
        "msgtype": "text",
        "text": {"content": text},
    }
    if chattype:
        body["chattype"] = chattype
    if chatid:
        body["chatid"] = chatid
    return {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": req_id},
        "body": body,
    }


def test_wecom_config_loading_env_and_example(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[wecom]
enabled = true
heartbeat_interval_sec = 15
send_ack = true
ack_message = "稍等"

[[wecom.bots]]
name = "personal"
bot_id = "bot-personal"
secret_env = "TEST_WECOM_SECRET_P"
orca_bot = "assistant"
mention_names = ["assistant-bot", "assistant-alias"]
allow_users = ["u_owner"]
welcome_message = "hi"

[[wecom.bots.user_routes]]
userid = "u_user2"
orca_bot = "work"
agent = "codex"

[[wecom.bots]]
name = "work"
bot_id = "bot-work"
secret_env = "TEST_WECOM_SECRET_W"
route = "work"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_WECOM_SECRET_P", "secret-from-env-p")
    monkeypatch.setenv("TEST_WECOM_SECRET_W", "secret-from-env-w")
    monkeypatch.delenv("WECOM_BOT_ID", raising=False)
    monkeypatch.delenv("WECOM_SECRET", raising=False)

    cfg = load_or_init_config(config_path=cfg_path, data_dir=tmp_path / "data")
    assert cfg.wecom.enabled is True
    assert cfg.wecom.heartbeat_interval_sec == 15.0
    assert cfg.wecom.ack_message == "稍等"
    assert [b.name for b in cfg.wecom.bots] == ["personal", "work"]
    p, w = cfg.wecom.bots
    assert p.bot_id == "bot-personal"
    assert p.resolve_bot_id() == "bot-personal"
    assert p.resolve_secret() == "secret-from-env-p"
    assert p.secret_source() == "env:TEST_WECOM_SECRET_P"
    assert "secret-from-env-p" not in repr(p)
    assert p.orca_bot == "assistant"
    assert p.mention_names == ["assistant-bot", "assistant-alias"]
    assert p.allow_users == ["u_owner"]
    assert p.welcome_message == "hi"
    assert len(p.user_routes) == 1
    assert p.user_routes[0].userid == "u_user2"
    assert p.user_routes[0].orca_bot == "work"
    assert p.user_routes[0].agent == "codex"
    assert p.find_user_route("u_user2") is not None
    assert p.find_user_route("U_USER2") is not None
    assert p.is_user_allowed("u_owner") is True
    assert p.is_user_allowed("stranger") is False
    assert w.route == "work"
    assert w.resolve_secret() == "secret-from-env-w"

    errors, _warnings = validate_wecom_config(cfg)
    assert errors == []

    # Env-only fallback when there is no [wecom] section.
    env_cfg_path = tmp_path / "env-only.toml"
    env_cfg_path.write_text("allow_from = []\n", encoding="utf-8")
    monkeypatch.setenv("WECOM_BOT_ID", "env-bot-id")
    monkeypatch.setenv("WECOM_SECRET", "env-secret-value")
    monkeypatch.setenv("WECOM_BOT_NAME", "envbot")
    monkeypatch.setenv("WECOM_ORCA_BOT", "assistant")
    env_cfg = load_or_init_config(config_path=env_cfg_path, data_dir=tmp_path / "data2")
    assert env_cfg.wecom.enabled is True
    assert len(env_cfg.wecom.bots) == 1
    assert env_cfg.wecom.bots[0].name == "envbot"
    assert env_cfg.wecom.bots[0].bot_id == "env-bot-id"
    assert env_cfg.wecom.bots[0].resolve_secret() == "env-secret-value"
    assert env_cfg.wecom.bots[0].orca_bot == "assistant"

    # config.example.toml must parse cleanly with env-provided secrets.
    example_src = Path(__file__).resolve().parents[1] / "config.example.toml"
    example_path = tmp_path / "example.toml"
    example_path.write_text(
        example_src.read_text(encoding="utf-8").replace(
            "~/.local/share/wechat-orca-bridge/inbox", str(tmp_path / "inbox")
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("WECOM_SECRET_PERSONAL", "ex-secret-1")
    monkeypatch.setenv("WECOM_SECRET_WORK", "ex-secret-2")
    example_cfg = load_or_init_config(config_path=example_path, data_dir=tmp_path / "data3")
    assert example_cfg.wecom.enabled is True
    assert [b.name for b in example_cfg.wecom.bots] == ["personal", "work"]
    ex_errors, _ = validate_wecom_config(example_cfg)
    assert ex_errors == []


def test_wecom_multi_bot_and_user_routing(tmp_path: Path) -> None:
    personal = _make_bot(
        "personal",
        orca_bot="assistant",
        user_routes=[
            WeComUserRouteConfig(userid="u_user2", orca_bot="work"),
            WeComUserRouteConfig(userid="u_strategy", route="strategy"),
        ],
    )
    work = _make_bot("work", orca_bot="work", agent="antigravity")
    cfg = _make_cfg(tmp_path, [personal, work])

    assert resolve_wecom_binding(cfg, personal, "u_owner").bot_name == "assistant"
    assert resolve_wecom_binding(cfg, personal, "u_owner").name == "default"
    user2_route = resolve_wecom_binding(cfg, personal, "u_user2")
    assert user2_route.bot_name == "work"
    assert user2_route.name == "work"
    strategy_route = resolve_wecom_binding(cfg, personal, "u_strategy")
    assert strategy_route.name == "strategy"
    assert strategy_route.target_type == "worktree"

    # Unknown static bot name becomes an ad-hoc bot route.
    custom = _make_bot("custom", orca_bot="自定义Bot", agent="codex")
    cfg.routes["unused"] = cfg.routes["default"]
    resolved_custom = resolve_wecom_binding(cfg, custom, "u1")
    assert resolved_custom.name == "bot:自定义Bot"
    assert resolved_custom.bot_name == "自定义Bot"
    assert resolved_custom.agent == "codex"

    # Plain text uses bot/sender binding.
    res = resolve_wecom_inbound_route("帮我规划周末", cfg, personal, "u_user2")
    assert res.match is not None
    assert res.match.route.bot_name == "work"
    assert res.match.matched_by == "binding"
    assert res.match.body_text == "帮我规划周末"

    res_owner = resolve_wecom_inbound_route("查下日程", cfg, personal, "u_owner")
    assert res_owner.match is not None
    assert res_owner.match.route.bot_name == "assistant"

    # Explicit prefix overrides binding.
    res_prefix = resolve_wecom_inbound_route("/assistant 查日程", cfg, work, "u_owner")
    assert res_prefix.match is not None
    assert res_prefix.match.route.name == "default"
    assert res_prefix.match.body_text == "查日程"
    assert res_prefix.match.matched_by == "prefix"

    res_strategy = resolve_wecom_inbound_route("/strategy 归档资料", cfg, work, "u_owner")
    assert res_strategy.match is not None
    assert res_strategy.match.route.name == "strategy"
    assert res_strategy.match.body_text == "归档资料"

    # Explicit @Bot overrides binding; dynamic @Bot resolves via orca bot list.
    res_at = resolve_wecom_inbound_route("@work 看下需求", cfg, personal, "u_owner")
    assert res_at.match is not None
    assert res_at.match.route.name == "work"
    assert res_at.match.body_text == "看下需求"
    assert res_at.match.matched_by in {"prefix", "at_bot"}

    orca = RecordingOrca()
    res_dyn = resolve_wecom_inbound_route(
        "@新Bot 测试", cfg, personal, "u_owner", list_bots_fn=orca.list_bots
    )
    assert res_dyn.match is not None
    assert res_dyn.match.route.name == "bot:新Bot"
    assert res_dyn.match.route.bot_name == "新Bot"
    assert res_dyn.match.route.agent == "codex"
    assert res_dyn.match.body_text == "测试"

    res_unknown = resolve_wecom_inbound_route(
        "@不存在测试 你好", cfg, personal, "u_owner", list_bots_fn=orca.list_bots
    )
    assert res_unknown.match is None
    assert "/assistant" in res_unknown.hint_text

    # WeCom prompt enrichment keeps platform wording distinct.
    inbound = parse_msg_callback(
        _msg_frame(
            bot_id="bot-personal",
            userid="u_owner",
            text="查下日程",
            msgid="m-prompt",
            req_id="r-prompt",
        ),
        bot_name="personal",
    )
    prompt = build_agent_prompt(
        inbound.extracted,
        res_owner.match,
        cfg,
        platform="WeCom",
        push_hint="POST http://127.0.0.1:8789/wecom/send",
    )
    assert "[WeCom Bridge 入站消息]" in prompt
    assert "WeCom 用户 ID: u_owner" in prompt
    assert "/wecom/send" in prompt
    assert "企业微信" in prompt


def test_wecom_service_end_to_end_ack_dedup_routing_and_commands(tmp_path: Path) -> None:
    key = bytes(range(32))
    png_plain = b"\x89PNG\r\n\x1a\n" + b"ok-image"
    enc_png = _aes_256_cbc_encrypt(png_plain, key)

    def http_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/ok.png"):
            return httpx.Response(200, content=enc_png)
        return httpx.Response(500)

    personal = _make_bot(
        "personal",
        orca_bot="assistant",
        mention_names=["小助手"],
        allow_users=["u_owner", "u_user2"],
        user_routes=[WeComUserRouteConfig(userid="u_user2", orca_bot="work")],
    )
    work = _make_bot("work", orca_bot="work", agent="antigravity")
    cfg = _make_cfg(
        tmp_path,
        [personal, work],
        ack_message="已收到，测试中…",
        max_sends_per_minute=0,
    )
    state = StateStore(tmp_path / "data" / "state.db")
    orca = RecordingOrca()
    http = httpx.Client(transport=httpx.MockTransport(http_handler))
    service = WeComService(
        cfg,
        state,
        orca=orca,
        http_client=http,
        async_dispatch=False,
        sleep_fn=lambda _s: None,
    )
    conn_p = FakeConnection(personal)
    conn_w = FakeConnection(work)

    try:
        # 1. Normal message: quick ACK stream + final stream, same req_id & stream id.
        frame1 = _msg_frame(
            bot_id="bot-personal",
            userid="u_owner",
            text="查下日程",
            msgid="m-1",
            req_id="req-1",
        )
        assert service._on_msg_callback(frame1, conn_p) is True
        assert len(orca.turns) == 1
        turn = orca.turns[0]
        assert turn["route"].bot_name == "assistant"
        assert turn["user"] == "wecom:personal:u_owner"
        assert "[WeCom Bridge 入站消息]" in turn["prompt"]
        assert "[用户内容]\n查下日程" in turn["prompt"]
        assert "/wecom/send" in turn["prompt"]
        assert len(conn_p.frames) == 2
        ack, final = conn_p.frames
        assert ack["cmd"] == "aibot_respond_msg"
        assert ack["headers"]["req_id"] == "req-1"
        assert ack["body"]["stream"]["finish"] is False
        assert ack["body"]["stream"]["content"] == "已收到，测试中…"
        assert final["headers"]["req_id"] == "req-1"
        assert final["body"]["stream"]["finish"] is True
        assert final["body"]["stream"]["id"] == ack["body"]["stream"]["id"]
        assert "[assistant] 回复1" in final["body"]["stream"]["content"]

        # 2. Duplicate msgid is ignored.
        assert service._on_msg_callback(frame1, conn_p) is False
        assert len(conn_p.frames) == 2
        assert len(orca.turns) == 1

        # 3. Group @ mention is stripped before routing.
        frame2 = _msg_frame(
            bot_id="bot-personal",
            userid="u_owner",
            text="@小助手 帮我看下需求",
            msgid="m-2",
            req_id="req-2",
            chattype="group",
            chatid="chat-group-1",
        )
        assert service._on_msg_callback(frame2, conn_p) is True
        assert len(orca.turns) == 2
        assert "[用户内容]\n帮我看下需求" in orca.turns[1]["prompt"]
        assert "小助手" not in orca.turns[1]["prompt"].split("[用户内容]\n", 1)[1].split("\n\n", 1)[0]
        assert conn_p.frames[-1]["body"]["stream"]["finish"] is True

        # 4. Per-sender user route overrides bot binding.
        frame3 = _msg_frame(
            bot_id="bot-personal",
            userid="u_user2",
            text="做需求分析",
            msgid="m-3",
            req_id="req-3",
        )
        assert service._on_msg_callback(frame3, conn_p) is True
        assert orca.turns[-1]["route"].bot_name == "work"
        assert orca.turns[-1]["user"] == "wecom:personal:u_user2"

        # 5. Explicit slash prefix overrides bot/sender binding.
        frame4 = _msg_frame(
            bot_id="bot-personal",
            userid="u_owner",
            text="/work 帮我看",
            msgid="m-4",
            req_id="req-4",
        )
        assert service._on_msg_callback(frame4, conn_p) is True
        assert orca.turns[-1]["route"].name == "work"
        assert "[用户内容]\n帮我看" in orca.turns[-1]["prompt"]

        # 6. Second bot has independent routing and session namespace.
        frame5 = _msg_frame(
            bot_id="bot-work",
            userid="u_user2",
            text="直接消息",
            msgid="m-5",
            req_id="req-5",
        )
        assert service._on_msg_callback(frame5, conn_w) is True
        assert orca.turns[-1]["route"].bot_name == "work"
        assert orca.turns[-1]["user"] == "wecom:work:u_user2"

        # 7. Unauthorized sender dropped (no frames, no Orca turn).
        turns_before = len(orca.turns)
        frames_before = len(conn_p.frames)
        stranger = _msg_frame(
            bot_id="bot-personal",
            userid="stranger",
            text="hi",
            msgid="m-stranger",
            req_id="req-stranger",
        )
        assert service._on_msg_callback(stranger, conn_p) is False
        assert len(orca.turns) == turns_before
        assert len(conn_p.frames) == frames_before

        # 8. Built-in commands: /help and /status do not wake Orca; /help skips quick ACK.
        frames_before = len(conn_p.frames)
        help_frame = _msg_frame(
            bot_id="bot-personal",
            userid="u_owner",
            text="/help",
            msgid="m-help",
            req_id="req-help",
        )
        assert service._on_msg_callback(help_frame, conn_p) is True
        assert len(orca.turns) == turns_before
        assert len(conn_p.frames) == frames_before + 1
        assert "/assistant" in conn_p.frames[-1]["body"]["stream"]["content"]

        status_frame = _msg_frame(
            bot_id="bot-personal",
            userid="u_owner",
            text="/status",
            msgid="m-status",
            req_id="req-status",
        )
        assert service._on_msg_callback(status_frame, conn_p) is True
        assert len(orca.turns) == turns_before
        status_text = conn_p.frames[-1]["body"]["stream"]["content"]
        assert "当前企业微信用户" in status_text
        assert "wecom:personal:u_owner" in status_text

        # 9. /new clears the bound route's session for this WeCom user key.
        state.set_route_session("default", "wecom:personal:u_owner", "orca_session_id:old")
        new_frame = _msg_frame(
            bot_id="bot-personal",
            userid="u_owner",
            text="/new",
            msgid="m-new",
            req_id="req-new",
        )
        assert service._on_msg_callback(new_frame, conn_p) is True
        assert state.get_route_session("default", "wecom:personal:u_owner") is None
        assert "已清除缓存会话" in conn_p.frames[-1]["body"]["stream"]["content"]

        # 10. Media download failure degrades gracefully with a hint reply.
        turns_before = len(orca.turns)
        fail_frame = {
            "cmd": "aibot_msg_callback",
            "headers": {"req_id": "req-media-fail"},
            "body": {
                "msgid": "m-media-fail",
                "aibotid": "bot-personal",
                "chattype": "single",
                "from": {"userid": "u_owner"},
                "msgtype": "image",
                "image": {
                    "url": "https://media.example/fail.png",
                    "aeskey": base64.b64encode(key).decode("ascii"),
                },
            },
        }
        assert service._on_msg_callback(fail_frame, conn_p) is True
        assert len(orca.turns) == turns_before
        fail_reply = conn_p.frames[-1]["body"]["stream"]["content"]
        assert "附件下载失败" in fail_reply

        # 11. Media download success saves to the shared inbox and passes the path to Orca.
        ok_frame = {
            "cmd": "aibot_msg_callback",
            "headers": {"req_id": "req-media-ok"},
            "body": {
                "msgid": "m-media-ok",
                "aibotid": "bot-personal",
                "chattype": "single",
                "from": {"userid": "u_owner"},
                "msgtype": "image",
                "image": {
                    "url": "https://media.example/ok.png",
                    "aeskey": base64.b64encode(key).decode("ascii"),
                },
            },
        }
        assert service._on_msg_callback(ok_frame, conn_p) is True
        assert len(orca.turns) == turns_before + 1
        media_prompt = orca.turns[-1]["prompt"]
        assert "[已解密保存的本地附件]" in media_prompt
        saved_paths = list((tmp_path / "data" / "inbox").rglob("m-media-ok_image.png"))
        assert len(saved_paths) == 1
        assert saved_paths[0].read_bytes() == png_plain
        assert str(saved_paths[0]) in media_prompt

        # 12. enter_chat event sends welcome message only when configured.
        welcome_conn = FakeConnection(
            _make_bot("welcome", welcome_message="欢迎使用企业微信机器人")
        )
        service._on_event_callback(
            {
                "cmd": "aibot_event_callback",
                "headers": {"req_id": "req-enter"},
                "body": {
                    "msgid": "e-enter",
                    "aibotid": "bot-welcome",
                    "from": {"userid": "u_owner"},
                    "msgtype": "event",
                    "event": {"eventtype": "enter_chat"},
                },
            },
            welcome_conn,
        )
        assert len(welcome_conn.frames) == 1
        assert welcome_conn.frames[0]["cmd"] == "aibot_respond_welcome_msg"
        assert welcome_conn.frames[0]["headers"]["req_id"] == "req-enter"
    finally:
        service.shutdown()
        http.close()
        state.close()


def test_wecom_async_quick_ack_and_concurrency(tmp_path: Path) -> None:
    class BlockingOrca(RecordingOrca):
        def __init__(self) -> None:
            super().__init__()
            self.gate = threading.Event()
            self.started = threading.Event()

        def run_turn(self, route, wechat_user_id, prompt, state, *, wait_timeout_sec=600):
            self.started.set()
            assert self.gate.wait(5.0)
            return super().run_turn(route, wechat_user_id, prompt, state, wait_timeout_sec=wait_timeout_sec)

    bot = _make_bot("personal", orca_bot="assistant")
    cfg = _make_cfg(tmp_path, [bot], max_sends_per_minute=0)
    state = StateStore(tmp_path / "data" / "state.db")
    orca = BlockingOrca()
    service = WeComService(cfg, state, orca=orca, async_dispatch=True)
    conn = FakeConnection(bot)
    try:
        frame = _msg_frame(
            bot_id="bot-personal",
            userid="u_owner",
            text="长时间任务",
            msgid="m-async",
            req_id="req-async",
        )
        started = time.monotonic()
        assert service._on_msg_callback(frame, conn) is True
        assert time.monotonic() - started < 1.0
        # Quick ACK is sent before the Orca turn finishes.
        assert orca.started.wait(2.0)
        assert len(conn.frames) == 1
        assert conn.frames[0]["body"]["stream"]["finish"] is False
        orca.gate.set()
        deadline = time.monotonic() + 2.0
        while len(conn.frames) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(conn.frames) == 2
        assert conn.frames[1]["body"]["stream"]["finish"] is True
        assert "[assistant] 回复1" in conn.frames[1]["body"]["stream"]["content"]
    finally:
        orca.gate.set()
        service.shutdown()
        state.close()


def test_wecom_proactive_push_and_rate_limit(tmp_path: Path) -> None:
    bot = _make_bot("personal", orca_bot="assistant")
    clock = [0.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return clock[0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock[0] += sec

    cfg = _make_cfg(tmp_path, [bot], max_sends_per_minute=1)
    state = StateStore(tmp_path / "data" / "state.db")
    service = WeComService(
        cfg,
        state,
        orca=RecordingOrca(),
        async_dispatch=False,
        monotonic_fn=fake_clock,
        sleep_fn=fake_sleep,
    )
    conn = FakeConnection(bot)
    service._connections[bot.name] = conn  # type: ignore[assignment]
    try:
        res = service.send_proactive(
            bot_name="personal",
            chatid="u_owner",
            chat_type="single",
            text="日报：全部完成",
        )
        assert res["ok"] is True
        assert res["chat_type"] == 1
        frame = conn.frames[-1]
        assert frame["cmd"] == "aibot_send_msg"
        assert frame["headers"]["req_id"] == res["req_id"]
        assert frame["body"] == {
            "chatid": "u_owner",
            "msgtype": "markdown",
            "markdown": {"content": "日报：全部完成"},
            "chat_type": 1,
        }

        # Second send within the same minute sleeps until the sliding window frees up.
        service.send_proactive(
            bot_name="personal",
            chatid="u_owner",
            chat_type=2,
            text="群推送",
        )
        assert len(sleeps) == 1
        assert sleeps[0] > 59.0
        assert conn.frames[-1]["body"]["chat_type"] == 2

        with pytest.raises(WeComNotFoundError):
            service.send_proactive(bot_name="nope", chatid="x", text="y")
        with pytest.raises(ValueError):
            service.send_proactive(bot_name="personal", chatid="x", chat_type="channel", text="y")
        with pytest.raises(ValueError):
            service.send_proactive(bot_name="personal", chatid="x", text="")

        conn.connected = False
        with pytest.raises(WeComDispatchError):
            service.send_proactive(bot_name="personal", chatid="x", text="y")
    finally:
        service.shutdown()
        state.close()


class FakeTransport:
    def __init__(
        self,
        *,
        auto_subscribe: bool = True,
        subscribe_errcode: int = 0,
        initial_frames: list[dict] | None = None,
        after_subscribe_frames: list[dict] | None = None,
        fail_recv: bool = False,
        fail_connect: bool = False,
    ) -> None:
        self.sent: list[dict] = []
        self._queue: queue.Queue[dict] = queue.Queue()
        self.closed = False
        self.auto_subscribe = auto_subscribe
        self.subscribe_errcode = subscribe_errcode
        self.after_subscribe_frames = list(after_subscribe_frames or [])
        self.fail_recv = fail_recv
        if fail_connect:
            raise ConnectionError("connect failed")
        for frame in initial_frames or []:
            self._queue.put(frame)

    def send_json(self, payload: dict) -> None:
        self.sent.append(payload)
        if self.auto_subscribe and payload.get("cmd") == "aibot_subscribe":
            self._queue.put(
                {
                    "headers": {"req_id": payload["headers"]["req_id"]},
                    "errcode": self.subscribe_errcode,
                    "errmsg": "ok" if self.subscribe_errcode == 0 else "invalid secret",
                }
            )
            for frame in self.after_subscribe_frames:
                self._queue.put(frame)

    def recv_json(self, timeout: float | None = None) -> dict | None:
        if self.closed:
            raise ConnectionError("transport closed")
        if self.fail_recv:
            raise ConnectionError("recv failed")
        try:
            return self._queue.get(timeout=timeout if timeout is not None else 0.05)
        except queue.Empty:
            return None

    def close(self) -> None:
        self.closed = True


def test_wecom_connection_subscribe_callback_and_secret_safety() -> None:
    bot = _make_bot("personal", secret="super-secret-value")
    cfg = WeComConfig(enabled=True, bots=[bot], heartbeat_interval_sec=30.0, recv_timeout_sec=0.05)
    callback_frame = _msg_frame(
        bot_id="bot-personal",
        userid="u_owner",
        text="hello",
        msgid="m-conn",
        req_id="req-conn",
    )
    transport = FakeTransport(initial_frames=[callback_frame])
    got: list[dict] = []
    done = threading.Event()

    def on_msg(frame: dict, conn: WeComBotConnection) -> None:
        got.append(frame)
        done.set()
        conn.stop()

    conn = WeComBotConnection(
        bot,
        cfg,
        on_msg_callback=on_msg,
        transport_factory=lambda _url, _timeout: transport,
    )
    thread = threading.Thread(target=conn.run_forever, daemon=True)
    thread.start()
    try:
        assert done.wait(2.0)
    finally:
        conn.stop()
        thread.join(timeout=2.0)

    assert len(got) == 1
    assert got[0]["body"]["msgid"] == "m-conn"
    assert transport.sent[0]["cmd"] == "aibot_subscribe"
    assert transport.sent[0]["body"] == {"bot_id": "bot-personal", "secret": "super-secret-value"}
    assert transport.sent[0]["headers"]["req_id"]
    assert transport.closed is True

    # Subscribe rejection surfaces errcode without leaking the secret.
    bad_transport = FakeTransport(subscribe_errcode=40001)
    bad_conn = WeComBotConnection(
        bot,
        cfg,
        transport_factory=lambda _url, _timeout: bad_transport,
    )
    with pytest.raises(WeComSubscribeError) as exc_info:
        bad_conn._run_session()
    assert "40001" in str(exc_info.value)
    assert "super-secret-value" not in str(exc_info.value)


def test_wecom_connection_reconnect_backoff_disconnect_and_heartbeat() -> None:
    bot = _make_bot("personal")
    cfg = WeComConfig(
        enabled=True,
        bots=[bot],
        heartbeat_interval_sec=0.05,
        reconnect_base_delay_sec=2.0,
        reconnect_max_delay_sec=10.0,
        recv_timeout_sec=0.05,
    )

    # Exponential backoff on consecutive connection failures: 2, 4, 8 (capped at 10).
    delays: list[float] = []
    holder: dict[str, WeComBotConnection] = {}

    def wait_fn(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= 3:
            holder["conn"].stop()

    failing_factory_calls = 0

    def failing_factory(_url: str, _timeout: float) -> FakeTransport:
        nonlocal failing_factory_calls
        failing_factory_calls += 1
        return FakeTransport(fail_recv=True)

    conn = WeComBotConnection(
        bot,
        cfg,
        transport_factory=failing_factory,
        wait_fn=wait_fn,
    )
    holder["conn"] = conn
    conn.run_forever()
    assert failing_factory_calls == 3
    assert delays == [2.0, 4.0, 8.0]

    # disconnected_event triggers a reconnect with base delay.
    disconn_delays: list[float] = []
    disconn_holder: dict[str, WeComBotConnection] = {}

    def disconn_wait(delay: float) -> None:
        disconn_delays.append(delay)
        disconn_holder["conn"].stop()

    disconnected_frame = {
        "cmd": "aibot_event_callback",
        "headers": {"req_id": "req-disc"},
        "body": {
            "msgid": "m-disc",
            "aibotid": "bot-personal",
            "msgtype": "event",
            "event": {"eventtype": "disconnected_event"},
        },
    }
    disc_transport = FakeTransport(after_subscribe_frames=[disconnected_frame])
    dconn = WeComBotConnection(
        bot,
        cfg,
        transport_factory=lambda _url, _timeout: disc_transport,
        wait_fn=disconn_wait,
    )
    disconn_holder["conn"] = dconn
    dconn.run_forever()
    assert disconn_delays == [2.0]

    # Heartbeat ping is sent after heartbeat_interval_sec.
    hb_transport = FakeTransport()
    hb_conn = WeComBotConnection(
        bot,
        WeComConfig(
            enabled=True,
            bots=[bot],
            heartbeat_interval_sec=0.05,
            recv_timeout_sec=0.05,
        ),
        transport_factory=lambda _url, _timeout: hb_transport,
    )
    hb_thread = threading.Thread(target=hb_conn.run_forever, daemon=True)
    hb_thread.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if any(frame.get("cmd") == "ping" for frame in hb_transport.sent):
                break
            time.sleep(0.01)
        pings = [frame for frame in hb_transport.sent if frame.get("cmd") == "ping"]
        assert pings
        assert pings[0]["headers"]["req_id"]
    finally:
        hb_conn.stop()
        hb_thread.join(timeout=2.0)


def test_http_wecom_send_endpoint_and_health(tmp_path: Path) -> None:
    bot = _make_bot("personal", orca_bot="assistant")
    cfg = _make_cfg(tmp_path, [bot], max_sends_per_minute=0)
    cfg.http_api.host = "127.0.0.1"
    cfg.http_api.port = 0
    cfg.http_api.bearer_token = "wecom-bearer-token"
    state = StateStore(tmp_path / "data" / "state.db")
    service = WeComService(cfg, state, orca=RecordingOrca(), async_dispatch=False)
    conn = FakeConnection(bot)
    service._connections[bot.name] = conn  # type: ignore[assignment]
    dispatcher = WeComNotifyDispatcher(service)
    server, _thread = start_http_server(cfg, None, None, wecom_dispatcher=dispatcher)
    base = f"http://127.0.0.1:{server.server_port}"
    headers = {"Authorization": "Bearer wecom-bearer-token"}
    try:
        with httpx.Client() as http:
            # Unauthorized
            unauth = http.post(f"{base}/wecom/send", json={"bot": "personal", "to": "u1", "text": "hi"})
            assert unauth.status_code == 401

            # Health includes WeCom bot status
            health = http.get(f"{base}/health")
            assert health.status_code == 200
            hbody = health.json()
            assert hbody["ok"] is True
            assert hbody["wecom_bots"] == ["personal"]
            assert hbody["wecom_connected_bots"] == ["personal"]

            # Existing /send is unavailable in WeCom-only mode; behaviour otherwise unchanged.
            legacy = http.post(f"{base}/send", headers=headers, json={"text": "hi"})
            assert legacy.status_code == 503

            # Single-chat proactive push
            ok = http.post(
                f"{base}/wecom/send",
                headers=headers,
                json={"bot": "personal", "to": "u_owner", "chat_type": "single", "text": "推送测试"},
            )
            assert ok.status_code == 200
            body = ok.json()
            assert body["ok"] is True
            assert body["bot"] == "personal"
            assert body["chatid"] == "u_owner"
            assert body["chat_type"] == 1
            assert conn.frames[-1]["cmd"] == "aibot_send_msg"
            assert conn.frames[-1]["body"]["chat_type"] == 1
            assert conn.frames[-1]["body"]["markdown"]["content"] == "推送测试"

            # Group proactive push via chat_type integer
            ok_group = http.post(
                f"{base}/wecom/send",
                headers=headers,
                json={"bot": "personal", "chatid": "chat-group-1", "chat_type": 2, "text": "群推送"},
            )
            assert ok_group.status_code == 200
            assert conn.frames[-1]["body"]["chatid"] == "chat-group-1"
            assert conn.frames[-1]["body"]["chat_type"] == 2

            # Unknown bot -> 404, invalid input -> 400, files unsupported -> 400
            unknown = http.post(
                f"{base}/wecom/send",
                headers=headers,
                json={"bot": "nope", "to": "u1", "text": "hi"},
            )
            assert unknown.status_code == 404
            bad_type = http.post(
                f"{base}/wecom/send",
                headers=headers,
                json={"bot": "personal", "to": "u1", "chat_type": "channel", "text": "hi"},
            )
            assert bad_type.status_code == 400
            empty = http.post(
                f"{base}/wecom/send",
                headers=headers,
                json={"bot": "personal", "to": "u1", "text": ""},
            )
            assert empty.status_code == 400
            file_push = http.post(
                f"{base}/wecom/send",
                headers=headers,
                json={"bot": "personal", "to": "u1", "text": "hi", "file_path": "/tmp/a.bin"},
            )
            assert file_push.status_code == 400
    finally:
        server.shutdown()
        server.server_close()
        service.shutdown()
        state.close()


def test_cli_wecom_check_masks_secret_and_parser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WECHAT_ORCA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("WECHAT_ORCA_DATA_DIR", str(data_dir))
    cfg_path = tmp_path / "wecom.toml"
    cfg_path.write_text(
        """
[wecom]
enabled = true

[[wecom.bots]]
name = "personal"
bot_id = "bot-personal"
secret_env = "CLI_WECOM_SECRET"
orca_bot = "assistant"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CLI_WECOM_SECRET", "very-secret-cli-value")
    monkeypatch.delenv("WECOM_BOT_ID", raising=False)
    monkeypatch.delenv("WECOM_SECRET", raising=False)

    assert cli_main(["wecom-check", "--config", str(cfg_path), "--json"]) == 0
    out = capsys.readouterr().out
    assert "very-secret-cli-value" not in out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["bots"][0]["name"] == "personal"
    assert payload["bots"][0]["secret_configured"] is True
    assert payload["bots"][0]["secret_source"] == "env:CLI_WECOM_SECRET"
    assert payload["errors"] == []

    # Missing secret makes check fail cleanly.
    monkeypatch.delenv("CLI_WECOM_SECRET", raising=False)
    assert cli_main(["wecom-check", "--config", str(cfg_path), "--json"]) == 1
    err_out = capsys.readouterr().out
    assert "very-secret-cli-value" not in err_out
    err_payload = json.loads(err_out)
    assert err_payload["ok"] is False
    assert err_payload["bots"][0]["secret_configured"] is False
    assert any("Secret" in e for e in err_payload["errors"])

    # Missing explicit config file fails without creating it.
    missing = tmp_path / "missing.toml"
    assert cli_main(["wecom-run", "--config", str(missing)]) == 1
    assert not missing.exists()

    args = build_parser().parse_args(["wecom-run", "--config", str(cfg_path), "--no-http"])
    assert args.command == "wecom-run"
    assert args.no_http is True
    assert args.config == str(cfg_path)
