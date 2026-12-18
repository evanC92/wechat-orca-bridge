from __future__ import annotations

import json
import subprocess
from pathlib import Path

from wechat_orca_bridge.config import AccountCredentials, RouteConfig, create_default_config, load_or_init_config, save_config
from wechat_orca_bridge.ilink_client import ExtractedMessage, ITEM_TYPE_FILE, InboundMediaFile
from wechat_orca_bridge.orca_runner import OrcaRunner
from wechat_orca_bridge.router import (
    build_agent_prompt,
    parse_at_mention,
    parse_builtin_command,
    resolve_inbound_route,
    resolve_route,
)
from wechat_orca_bridge.state import StateStore


def test_builtin_commands_without_llm(tmp_path: Path) -> None:
    cfg = create_default_config(data_dir=tmp_path / "data")
    cfg.allow_from = ["u1"]
    state = StateStore(tmp_path / "data" / "state.db")
    state.set_route_session("strategy", "u1", "orca_session_id:sess-strategy-1")
    state.set_route_session("bot:新Bot", "u1", "orca_session_id:sess-newbot-1")
    account = AccountCredentials("tok", "bot-1", "u1")

    fake_bots = [
        {"id": "b1", "name": "assistant", "agent": "claude", "paused": False},
        {"id": "b2", "name": "work", "agent": "antigravity", "paused": False},
        {"id": "b3", "name": "新Bot", "agent": "codex", "paused": False},
    ]

    res_help = parse_builtin_command(
        "/help", "u1", cfg, state, account=account, list_bots_fn=lambda: fake_bots
    )
    assert res_help.handled is True
    assert "/assistant" in res_help.reply_text
    assert "/work" in res_help.reply_text
    assert "/strategy" in res_help.reply_text
    assert "@work" in res_help.reply_text
    assert "@assistant" in res_help.reply_text
    assert "@strategy" in res_help.reply_text
    assert "@新Bot" in res_help.reply_text

    res_routes = parse_builtin_command(
        "/routes", "u1", cfg, state, account=account, list_bots_fn=lambda: fake_bots
    )
    assert res_routes.handled is True
    assert "strategy" in res_routes.reply_text
    assert "@work" in res_routes.reply_text
    assert "@新Bot (codex)" in res_routes.reply_text

    res_status = parse_builtin_command("/status", "u1", cfg, state, account=account)
    assert res_status.handled is True
    assert "orca_session_id:sess-strategy-1" in res_status.reply_text

    res_new = parse_builtin_command("/new strategy", "u1", cfg, state, account=account)
    assert res_new.handled is True
    assert state.get_route_session("strategy", "u1") is None

    res_new_dyn = parse_builtin_command("/new 新Bot", "u1", cfg, state, account=account)
    assert res_new_dyn.handled is True
    assert state.get_route_session("bot:新Bot", "u1") is None

    res_other = parse_builtin_command("/strategy 看一下这份报告", "u1", cfg, state, account=account)
    assert res_other.handled is False
    state.close()


def test_route_resolution_and_prompt_enrichment(tmp_path: Path) -> None:
    cfg = create_default_config(data_dir=tmp_path / "data")
    assert cfg.routes["default"].bot_name == "assistant"
    assert cfg.routes["default"].prefixes == ["/assistant", "/personal", "@assistant"]
    assert cfg.routes["work"].bot_name == "work"
    assert cfg.routes["work"].prefixes == ["/work", "@work"]
    assert cfg.routes["work"].agent == "antigravity"

    m_strategy = resolve_route("/strategy 整理资料", cfg)
    assert m_strategy.route.name == "strategy"
    assert m_strategy.body_text == "整理资料"

    m_ps = resolve_route("@strategy 整理资料", cfg)
    assert m_ps.route.name == "strategy"
    assert m_ps.body_text == "整理资料"

    m_strategy = resolve_route("/strategy", cfg)
    assert m_strategy.route.name == "strategy"
    assert m_strategy.body_text == ""

    m_cn = resolve_route("/strategy：分析主题", cfg)
    assert m_cn.route.name == "strategy"
    assert m_cn.body_text == "分析主题"

    m_personal_slash = resolve_route("/assistant 查下明天日程", cfg)
    assert m_personal_slash.route.name == "default"
    assert m_personal_slash.route.bot_name == "assistant"
    assert m_personal_slash.body_text == "查下明天日程"
    assert m_personal_slash.matched_by == "prefix"

    m_personal_en = resolve_route("/personal: check schedule", cfg)
    assert m_personal_en.route.name == "default"
    assert m_personal_en.body_text == "check schedule"

    m_work_slash = resolve_route("/work 帮我看下需求", cfg)
    assert m_work_slash.route.name == "work"
    assert m_work_slash.route.bot_name == "work"
    assert m_work_slash.body_text == "帮我看下需求"
    assert m_work_slash.matched_by == "prefix"

    m_work_slash_colon = resolve_route("/work：帮我看下", cfg)
    assert m_work_slash_colon.route.name == "work"
    assert m_work_slash_colon.body_text == "帮我看下"

    m_work = resolve_route("@work 帮我看下需求", cfg)
    assert m_work.route.name == "work"
    assert m_work.route.bot_name == "work"
    assert m_work.body_text == "帮我看下需求"

    m_work_colon = resolve_route("@work：帮我看下", cfg)
    assert m_work_colon.route.name == "work"
    assert m_work_colon.body_text == "帮我看下"

    m_work_nl = resolve_route("@work\n第一行\n第二行", cfg)
    assert m_work_nl.route.name == "work"
    assert m_work_nl.body_text == "第一行\n第二行"

    m_personal = resolve_route("@assistant 查下进度", cfg)
    assert m_personal.route.name == "default"
    assert m_personal.body_text == "查下进度"

    # Non-boundary prefix falls back to default (assistant)
    m_boundary = resolve_route("/strategyxyz hello", cfg)
    assert m_boundary.route.name == "default"
    assert m_boundary.matched_by == "default"

    # Boundary check for @workabc -> must NOT match static `work` route!
    assert parse_at_mention("@workabc 你好") == ("workabc", "你好")
    assert parse_at_mention("普通消息") is None

    attached = tmp_path / "inbox" / "2026-12-16" / "101_report.pdf"
    msg = ExtractedMessage(
        dedup_key="msg:101",
        msg_id="101",
        seq=1,
        from_user_id="u1",
        to_user_id="bot",
        context_token="ctx-1",
        create_time_ms=None,
        text="/strategy 分析附件",
        media_files=[InboundMediaFile(item_type=ITEM_TYPE_FILE, path=attached, filename="report.pdf")],
    )
    strategy_prompt = build_agent_prompt(msg, m_strategy, cfg)
    assert str(attached) in strategy_prompt
    assert "research/competitors" in strategy_prompt
    assert "strategy" in strategy_prompt

    personal_prompt = build_agent_prompt(msg, resolve_route("帮我提醒", cfg), cfg)
    assert "assistant" in personal_prompt
    assert "work" in personal_prompt
    assert "wechat-orca-bridge send" in personal_prompt
    assert "127.0.0.1:8789/send" in personal_prompt

    work_prompt = build_agent_prompt(msg, m_work, cfg)
    assert "work" in work_prompt
    assert "~/projects/strategy" in work_prompt
    assert str(attached) in work_prompt


def test_dynamic_at_bot_routing_and_custom_toml_route(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    data_dir = tmp_path / "data"
    cfg = create_default_config(data_dir=data_dir)
    # User-added custom route in config.toml still loads and works
    cfg.routes["custom_qa"] = RouteConfig(
        name="custom_qa",
        target_type="bot",
        prefixes=["/qa"],
        bot_name="质检助手",
        agent="claude",
    )
    save_config(cfg, cfg_path)
    loaded = load_or_init_config(config_path=cfg_path, data_dir=data_dir)
    assert "custom_qa" in loaded.routes
    assert resolve_route("/qa 检查一下", loaded).route.name == "custom_qa"

    bots = [
        {"id": "43d50091", "name": "assistant", "agent": "claude", "paused": False},
        {"id": "380da4f7", "name": "work", "agent": "antigravity", "paused": False},
        {"id": "99999999", "name": "新Bot", "agent": "codex", "paused": False},
    ]

    # 1. Dynamic @新Bot matches from `orca bot list`
    res_dyn = resolve_inbound_route("@新Bot 测试", loaded, list_bots_fn=lambda: bots)
    assert res_dyn.match is not None
    assert res_dyn.match.route.name == "bot:新Bot"
    assert res_dyn.match.route.bot_name == "新Bot"
    assert res_dyn.match.route.agent == "codex"
    assert res_dyn.match.body_text == "测试"
    assert res_dyn.match.matched_by == "at_bot"

    # 2. Partial token `@workabc` does NOT match `work`, falls through to unknown bot hint
    res_partial = resolve_inbound_route("@workabc 你好", loaded, list_bots_fn=lambda: bots)
    assert res_partial.match is None
    assert res_partial.unknown_bot_name == "workabc"
    assert "@work" in res_partial.hint_text
    assert "@assistant（默认）" in res_partial.hint_text

    # 3. Unknown `@不存在测试 你好` returns helpful hint mentioning /assistant, /work, and @bots
    res_unknown = resolve_inbound_route("@不存在测试 你好", loaded, list_bots_fn=lambda: bots)
    assert res_unknown.match is None
    assert res_unknown.unknown_bot_name == "不存在测试"
    assert "/assistant" in res_unknown.hint_text
    assert "/work" in res_unknown.hint_text
    assert "@新Bot" in res_unknown.hint_text
    assert "@strategy" in res_unknown.hint_text

    # 4. Plain message without @ or / routes to default (assistant) without calling list_bots_fn
    called = False

    def fail_if_called() -> list[dict]:
        nonlocal called
        called = True
        return bots

    res_default = resolve_inbound_route("明天早上提醒我开会", loaded, list_bots_fn=fail_if_called)
    assert called is False
    assert res_default.match is not None
    assert res_default.match.route.name == "default"
    assert res_default.match.route.bot_name == "assistant"


def test_orca_runner_bot_and_worktree_lifecycle(tmp_path: Path) -> None:
    cfg = create_default_config(data_dir=tmp_path / "data")
    state = StateStore(tmp_path / "data" / "state.db")

    recorded_cmds: list[list[str]] = []
    send_count = 0

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal send_count
        recorded_cmds.append(cmd)
        sub = cmd[1:3]
        if sub == ["bot", "chats"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "bot": "assistant",
                            "chats": [
                                {"id": "assistant-other", "title": "Other", "home": False, "closed": False},
                                {"id": "assistant-home-uuid", "title": "Home", "home": True, "closed": False},
                            ],
                        },
                    }
                ),
            )
        if sub == ["agent", "launch"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "launch": {
                                "outcome": {
                                    "kind": "structured",
                                    "handle": "orca_session_id:ps-chat-1",
                                }
                            }
                        },
                    }
                ),
            )
        if sub == ["agent", "send"]:
            send_count += 1
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"requestId": f"req-{send_count}"}}),
            )
        if sub == ["agent", "wait"]:
            req_id = cmd[3]
            if req_id == "req-2":
                return subprocess.CompletedProcess(
                    cmd,
                    2,
                    stdout=json.dumps({"ok": True, "result": {"status": "timed_out"}}),
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"status": "done", "outcome": "success"}}),
            )
        if sub == ["agent", "read"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "entries": [
                                {"kind": "message", "role": "user", "text": "hello"},
                                {"kind": "message", "role": "assistant", "text": "第一轮回复"},
                                {"kind": "message", "role": "user", "text": "second"},
                                {"kind": "message", "role": "assistant", "text": "最终结论：已归档"},
                            ]
                        },
                    }
                ),
            )
        raise AssertionError(f"Unexpected cmd: {cmd}")

    runner = OrcaRunner(orca_bin="orca", run_cmd=fake_run)

    # 1. Bot route (assistant) resolves Home Chat and persists it; second call reuses without calling bot chats again
    r1 = runner.run_turn(cfg.routes["default"], "u1", "你好 assistant", state)
    assert r1.status == "done"
    assert r1.session_id == "orca_session_id:assistant-home-uuid"
    assert r1.reply_text == "最终结论：已归档"
    assert state.get_route_session("default", "u1") == "orca_session_id:assistant-home-uuid"

    bot_chats_calls_before = sum(1 for c in recorded_cmds if c[1:3] == ["bot", "chats"])
    r2 = runner.run_turn(cfg.routes["default"], "u1", "第二轮", state)
    assert r2.status == "timed_out"
    bot_chats_calls_after = sum(1 for c in recorded_cmds if c[1:3] == ["bot", "chats"])
    assert bot_chats_calls_before == bot_chats_calls_after == 1

    # 2. Worktree route (strategy) launches chat and reuses session on subsequent turns
    r3 = runner.run_turn(cfg.routes["strategy"], "u1", "分析资料", state)
    assert r3.status == "done"
    assert r3.session_id == "orca_session_id:ps-chat-1"
    assert state.get_route_session("strategy", "u1") == "orca_session_id:ps-chat-1"

    launch_calls_before = sum(1 for c in recorded_cmds if c[1:3] == ["agent", "launch"])
    r4 = runner.run_turn(cfg.routes["strategy"], "u1", "继续补充", state)
    assert r4.status == "done"
    launch_calls_after = sum(1 for c in recorded_cmds if c[1:3] == ["agent", "launch"])
    assert launch_calls_before == launch_calls_after == 1

    state.close()


def test_orca_runner_real_cli_envelopes_regression(tmp_path: Path) -> None:
    """Regression test using exact real Orca CLI JSON envelopes for send/wait/read/launch/bot chats."""
    import pytest
    from wechat_orca_bridge.orca_runner import OrcaRunnerError

    cfg = create_default_config(data_dir=tmp_path / "data")
    state = StateStore(tmp_path / "data" / "state.db")

    real_pa_session = "59f5c6aa-d57d-4f30-834b-500d575444bc"
    real_request_id = "1a5868fb-2520-4e6f-9529-53185a087656"
    real_launch_session = "e343fb1a-afce-4892-a764-d94bf2d1fcfa"
    real_prompt = (
        "[WeChat Bridge 入站消息]\n"
        "- 路由: default (assistant)\n"
        "- 微信用户 ID: owner_u1\n"
        "- 消息 ID: msg-real-777\n\n"
        "[用户内容]\n"
        "帮我查下今天的日程"
    )

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        sub = cmd[1:3]
        if sub == ["bot", "chats"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "3239ad07-7fe2-4480-9cde-363bb068d7b9",
                        "ok": True,
                        "result": {
                            "bot": "assistant",
                            "chats": [
                                {
                                    "id": "teammate-home-id",
                                    "title": "Alice’s Home",
                                    "home": True,
                                    "homeOf": "teammate",
                                    "closed": False,
                                },
                                {
                                    "id": "closed-home-id",
                                    "title": "Home",
                                    "home": True,
                                    "homeOf": "owner",
                                    "closed": True,
                                },
                                {
                                    "id": real_pa_session,
                                    "title": "Home",
                                    "lastActivityAt": 1797427516291,
                                    "home": True,
                                    "homeOf": "owner",
                                    "self": False,
                                    "closed": False,
                                },
                            ],
                        },
                        "_meta": {"runtimeId": "99b42388-e04d-415a-96e9-4f8650807a03"},
                    }
                ),
            )
        if sub == ["agent", "launch"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "9f111111-2222-4333-8444-555555555555",
                        "ok": True,
                        "result": {
                            "outcome": {
                                "kind": "structured",
                                "handle": f"structured-agent-session-{real_launch_session}:7116f131-8ba5-4398-a3dd-fc7b3cbe315e",
                                "sessionId": real_launch_session,
                            },
                            "receipt": {
                                "detail": "Opened chat session per default surface setting.",
                            },
                            "worktreeId": "9fdc2f40-2633-42e0-b9a1-7e0c5085c6da::~/projects/strategy",
                            "operationId": "op_1797427516291_abc",
                        },
                        "_meta": {"runtimeId": "99b42388-e04d-415a-96e9-4f8650807a03"},
                    }
                ),
            )
        if sub == ["agent", "send"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "d4091503-c7f6-42b7-ad25-3363daabc9f9",
                        "ok": True,
                        "result": {
                            "status": "accepted",
                            "receipt": {
                                "v": 1,
                                "kind": "chat",
                                "orcaSessionId": real_pa_session,
                                "requestId": real_request_id,
                                "delivery": "admitted_submitted",
                                "chat": {"sessionId": real_pa_session},
                            },
                            "mutation": {
                                "requestId": real_request_id,
                                "replayed": False,
                            },
                        },
                    }
                ),
            )
        if sub == ["agent", "wait"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "a1b2c3d4-0000-4000-8000-000000000001",
                        "ok": True,
                        "result": {
                            "status": "done",
                            "outcome": {"status": "success"},
                            "orcaSessionId": real_pa_session,
                            "requestId": real_request_id,
                        },
                    }
                ),
            )
        if sub == ["agent", "read"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "0c906b7c-9c41-4424-aaee-b1821810b515",
                        "ok": True,
                        "result": {
                            "orcaSessionId": real_pa_session,
                            "kind": "chat",
                            "agent": "opencode",
                            "source": "chat",
                            "entries": [
                                {"kind": "message", "role": "user", "text": "之前的对话"},
                                {"kind": "message", "role": "assistant", "text": "旧回复"},
                                {
                                    "kind": "message",
                                    "role": "user",
                                    "text": "[WeChat Bridge 入站消息]\n- 路由: default (assistant)\n- 消息 ID: msg-real-777\n[shortened]",
                                    "shortened": True,
                                },
                                {"kind": "tool", "name": "shell", "state": "completed"},
                                {"kind": "message", "role": "assistant", "text": "第一段答复：已查询日历。"},
                                {"kind": "tool", "name": "read", "state": "completed"},
                                {"kind": "message", "role": "assistant", "text": "第二段答复：下午 3 点有评审会。"},
                                # Subsequent unrelated user turn in Home Chat should NOT bleed into our reply
                                {"kind": "message", "role": "user", "text": "UI 里用户新发的消息"},
                                {"kind": "message", "role": "assistant", "text": "这是给 UI 后续消息的回复"},
                            ],
                            "limited": True,
                            "state": "done",
                        },
                        "_meta": {"runtimeId": "99b42388-e04d-415a-96e9-4f8650807a03"},
                    }
                ),
            )
        raise AssertionError(f"Unexpected cmd: {cmd}")

    runner = OrcaRunner(orca_bin="orca", run_cmd=fake_run)

    # Bot route selects owner's open Home Chat and parses nested receipt.requestId, nested outcome, and exact turn reply
    res = runner.run_turn(cfg.routes["default"], "owner_u1", real_prompt, state)
    assert res.status == "done"
    assert res.outcome == "success"
    assert res.request_id == real_request_id
    assert res.session_id == f"orca_session_id:{real_pa_session}"
    assert res.reply_text == "第一段答复：已查询日历。\n\n第二段答复：下午 3 点有评审会。"

    # Worktree launch parses real top-level result.outcome.sessionId (not result.launch.outcome)
    launched_sid = runner.launch_worktree_chat("claude", "path:/tmp/repo")
    assert launched_sid == f"orca_session_id:{real_launch_session}"

    # Fallback when outcome.sessionId is absent and only structured-agent-session-<uuid>:<pane> handle is present
    def fake_launch_handle_only(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["agent", "launch"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "outcome": {
                                "kind": "structured",
                                "handle": f"structured-agent-session-{real_launch_session}:pane-999",
                            }
                        },
                    }
                ),
            )
        raise AssertionError(cmd)

    assert (
        OrcaRunner(run_cmd=fake_launch_handle_only).launch_worktree_chat("claude", "path:/tmp/repo")
        == f"orca_session_id:{real_launch_session}"
    )

    # Wait refused/unproven returns clean non-dict detail and refused send raises OrcaRunnerError
    def fake_refused(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["agent", "send"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"status": "refused", "code": "agent_terminal_handle", "message": "Terminal refused."},
                    }
                ),
            )
        if cmd[1:3] == ["agent", "wait"]:
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "status": "unproven",
                            "reason": "receipt_unavailable",
                            "requestId": real_request_id,
                        },
                    }
                ),
            )
        raise AssertionError(cmd)

    err_runner = OrcaRunner(run_cmd=fake_refused)
    with pytest.raises(OrcaRunnerError, match="agent_terminal_handle"):
        err_runner.send_chat_message(real_pa_session, "hi")

    st, out, _ = err_runner.wait_for_turn(real_request_id)
    assert st == "error"
    assert out == ""

    state.close()
