from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from wechat_orca_bridge.bridge import BridgeService
from wechat_orca_bridge.cli import main as cli_main
from wechat_orca_bridge.config import AccountCredentials, create_default_config, save_account, save_config
from wechat_orca_bridge.crypto import aes_ecb_encrypt
from wechat_orca_bridge.ilink_client import ILinkClient, ITEM_TYPE_FILE, ITEM_TYPE_TEXT, MESSAGE_TYPE_USER
from wechat_orca_bridge.orca_runner import OrcaRunner
from wechat_orca_bridge.state import StateStore


def test_bridge_e2e_route_ack_and_reply(tmp_path: Path) -> None:
    cfg = create_default_config(data_dir=tmp_path / "data")
    cfg.allow_from = ["owner_u1"]
    state = StateStore(tmp_path / "data" / "state.db")
    account = AccountCredentials("tok", "bot-1", "owner_u1", base_url="https://ilink.example.test")

    sent_texts: list[str] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/ilink/bot/getupdates"):
            return httpx.Response(
                200,
                json={
                    "ret": 0,
                    "get_updates_buf": "buf_2",
                    "msgs": [
                        {
                            "message_id": 501,
                            "seq": 10,
                            "from_user_id": "owner_u1",
                            "message_type": MESSAGE_TYPE_USER,
                            "context_token": "ctx-501",
                            "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "/strategy 调研主题 A"}}],
                        }
                    ],
                },
            )
        if url.endswith("/ilink/bot/getconfig"):
            return httpx.Response(200, json={"ret": 0, "typing_ticket": "tick-1"})
        if url.endswith("/ilink/bot/sendtyping"):
            return httpx.Response(200, json={"ret": 0})
        if url.endswith("/ilink/bot/sendmessage"):
            body = json.loads(request.content)
            for item in body["msg"]["item_list"]:
                if item.get("type") == ITEM_TYPE_TEXT:
                    sent_texts.append(item["text_item"]["text"])
            return httpx.Response(200, json={"ret": 0})
        return httpx.Response(404)

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        sub = cmd[1:3]
        if sub == ["agent", "launch"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"launch": {"outcome": {"kind": "structured", "handle": "orca_session_id:ps-99"}}}}),
            )
        if sub == ["agent", "send"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "result": {"requestId": "req-99"}}))
        if sub == ["agent", "wait"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "result": {"status": "done", "outcome": "success"}}))
        if sub == ["agent", "read"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "entries": [
                                {"kind": "message", "role": "user", "text": "prompt"},
                                {"kind": "message", "role": "assistant", "text": "已完成主题 A 归档与摘要。"},
                            ]
                        },
                    }
                ),
            )
        raise AssertionError(f"Unexpected cmd: {cmd}")

    client = ILinkClient(
        base_url="https://ilink.example.test",
        token="tok",
        http_client=httpx.Client(transport=httpx.MockTransport(http_handler)),
    )
    bridge = BridgeService(
        account=account,
        config=cfg,
        state=state,
        client=client,
        orca=OrcaRunner(run_cmd=fake_run),
        async_dispatch=False,
    )
    assert bridge.poll_once() == 1
    assert len(sent_texts) == 2
    assert "strategy" in sent_texts[0]
    assert sent_texts[1] == "已完成主题 A 归档与摘要。"
    state.close()


def test_cli_status_routes_and_launchd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WECHAT_ORCA_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("WECHAT_ORCA_DATA_DIR", str(data_dir))

    cfg = create_default_config(data_dir=data_dir)
    cfg.allow_from = ["wx_owner"]
    save_config(cfg, cfg_dir / "config.toml")
    save_account(AccountCredentials("tok", "bot-1", "wx_owner"), cfg_dir / "account.json")

    assert cli_main(["status", "--json"]) == 0
    out_status = json.loads(capsys.readouterr().out)
    assert out_status["logged_in"] is True
    assert out_status["ilink_bot_id"] == "bot-1"
    assert out_status["allow_from"] == ["wx_owner"]

    assert cli_main(["routes", "--json"]) == 0
    out_routes = json.loads(capsys.readouterr().out)
    assert "strategy" in out_routes["routes"]
    assert "work" in out_routes["routes"]

    assert cli_main(["launchd", "--workdir", str(tmp_path)]) == 0
    plist_out = capsys.readouterr().out
    assert "com.example.wechat-orca-bridge" in plist_out


def test_bridge_e2e_at_bot_routing_unknown_and_attachment(tmp_path: Path) -> None:
    cfg = create_default_config(data_dir=tmp_path / "data")
    cfg.allow_from = ["owner_u1"]
    state = StateStore(tmp_path / "data" / "state.db")
    account = AccountCredentials(
        "tok",
        "bot-1",
        "owner_u1",
        base_url="https://ilink.example.test",
        cdn_base_url="https://cdn.example.test/c2c",
    )

    aes_key = bytes(range(16))
    raw_file = b"competitor intel body"
    enc_file = aes_ecb_encrypt(raw_file, aes_key)
    enc_param = "enc_file_1"
    aes_key_b64 = base64.b64encode(aes_key).decode("ascii")

    batches = [
        # 1. Plain message without @ -> default (assistant)
        [
            {
                "message_id": 601,
                "seq": 1,
                "from_user_id": "owner_u1",
                "message_type": MESSAGE_TYPE_USER,
                "context_token": "ctx-601",
                "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "帮我记下明天买咖啡"}}],
            }
        ],
        # 2. @work 你好 -> work (work), prefix stripped
        [
            {
                "message_id": 602,
                "seq": 2,
                "from_user_id": "owner_u1",
                "message_type": MESSAGE_TYPE_USER,
                "context_token": "ctx-602",
                "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "@work 你好"}}],
            }
        ],
        # 3. @work：帮我看下 -> work (work), prefix stripped
        [
            {
                "message_id": 603,
                "seq": 3,
                "from_user_id": "owner_u1",
                "message_type": MESSAGE_TYPE_USER,
                "context_token": "ctx-603",
                "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "@work：帮我看下"}}],
            }
        ],
        # 4. @assistant 查下进度 -> default (assistant), prefix stripped
        [
            {
                "message_id": 604,
                "seq": 4,
                "from_user_id": "owner_u1",
                "message_type": MESSAGE_TYPE_USER,
                "context_token": "ctx-604",
                "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "@assistant 查下进度"}}],
            }
        ],
        # 5. Dynamic @新Bot 测试 -> bot:新Bot via `orca bot list --json`
        [
            {
                "message_id": 605,
                "seq": 5,
                "from_user_id": "owner_u1",
                "message_type": MESSAGE_TYPE_USER,
                "context_token": "ctx-605",
                "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "@新Bot 测试"}}],
            }
        ],
        # 6. Unknown @不存在测试 你好 -> hint without waking Orca
        [
            {
                "message_id": 606,
                "seq": 6,
                "from_user_id": "owner_u1",
                "message_type": MESSAGE_TYPE_USER,
                "context_token": "ctx-606",
                "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "@不存在测试 你好"}}],
            }
        ],
        # 7. File attachment + @work 存调研资料 -> passes local path to work
        [
            {
                "message_id": 607,
                "seq": 7,
                "from_user_id": "owner_u1",
                "message_type": MESSAGE_TYPE_USER,
                "context_token": "ctx-607",
                "item_list": [
                    {"type": ITEM_TYPE_TEXT, "text_item": {"text": "@work 存调研资料"}},
                    {
                        "type": ITEM_TYPE_FILE,
                        "file_item": {
                            "file_name": "report.txt",
                            "media": {"encrypt_query_param": enc_param, "aes_key": aes_key_b64},
                        },
                    },
                ],
            }
        ],
    ]
    poll_idx = 0
    sent_texts: list[str] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_idx
        url = str(request.url)
        if url.endswith("/ilink/bot/getupdates"):
            msgs = batches[poll_idx]
            poll_idx += 1
            return httpx.Response(200, json={"ret": 0, "get_updates_buf": f"buf_{poll_idx}", "msgs": msgs})
        if "/c2c/download" in url:
            return httpx.Response(200, content=enc_file)
        if url.endswith("/ilink/bot/getconfig"):
            return httpx.Response(200, json={"ret": 0, "typing_ticket": "tick-1"})
        if url.endswith("/ilink/bot/sendtyping"):
            return httpx.Response(200, json={"ret": 0})
        if url.endswith("/ilink/bot/sendmessage"):
            body = json.loads(request.content)
            for item in body["msg"]["item_list"]:
                if item.get("type") == ITEM_TYPE_TEXT:
                    sent_texts.append(item["text_item"]["text"])
            return httpx.Response(200, json={"ret": 0})
        return httpx.Response(404)

    bot_sessions = {
        "assistant": "sess-personal-1",
        "work": "sess-work-1",
        "新Bot": "sess-newbot-1",
    }
    session_to_bot = {f"orca_session_id:{v}": k for k, v in bot_sessions.items()}
    sends: list[tuple[str, str]] = []
    req_to_session: dict[str, str] = {}

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        sub = cmd[1:3]
        if sub == ["bot", "list"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "bot-list-1",
                        "ok": True,
                        "result": {
                            "bots": [
                                {"id": "43d5", "name": "assistant", "agent": "claude", "paused": False, "linked": [], "chats": {"count": 3, "home": True}},
                                {"id": "380d", "name": "work", "agent": "antigravity", "paused": False, "linked": [], "chats": {"count": 1, "home": True}},
                                {"id": "9999", "name": "新Bot", "agent": "codex", "paused": False, "linked": [], "chats": {"count": 1, "home": True}},
                            ],
                            "unreachable": [],
                        },
                    }
                ),
            )
        if sub == ["bot", "chats"]:
            bot_name = cmd[cmd.index("--bot") + 1]
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "bot": bot_name,
                            "chats": [{"id": bot_sessions[bot_name], "title": "Home", "home": True, "homeOf": "owner", "closed": False}],
                        },
                    }
                ),
            )
        if sub == ["agent", "send"]:
            sid = cmd[3]
            prompt_text = cmd[4]
            sends.append((sid, prompt_text))
            req_id = f"req-{len(sends)}"
            req_to_session[req_id] = sid
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"status": "accepted", "receipt": {"requestId": req_id}}}),
            )
        if sub == ["agent", "wait"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "result": {"status": "done", "outcome": "success"}}))
        if sub == ["agent", "read"]:
            sid = cmd[3]
            bot_label = session_to_bot[sid]
            last_prompt = [p for s, p in sends if s == sid][-1]
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "entries": [
                                {"kind": "message", "role": "user", "text": last_prompt},
                                {"kind": "message", "role": "assistant", "text": f"[{bot_label}回复] OK"},
                            ]
                        },
                    }
                ),
            )
        raise AssertionError(f"Unexpected cmd: {cmd}")

    client = ILinkClient(
        base_url="https://ilink.example.test",
        cdn_base_url="https://cdn.example.test/c2c",
        token="tok",
        http_client=httpx.Client(transport=httpx.MockTransport(http_handler)),
    )
    bridge = BridgeService(
        account=account,
        config=cfg,
        state=state,
        client=client,
        orca=OrcaRunner(run_cmd=fake_run),
        async_dispatch=False,
    )

    for _ in range(len(batches)):
        assert bridge.poll_once() == 1

    # Batch 6 (`@不存在测试`) must NOT have triggered an `agent send` (7 batches - 1 unknown = 6 sends)
    assert len(sends) == 6

    # Check exact targets and cleanly stripped bodies
    assert sends[0][0] == "orca_session_id:sess-personal-1"
    assert "[用户内容]\n帮我记下明天买咖啡" in sends[0][1]

    assert sends[1][0] == "orca_session_id:sess-work-1"
    assert "[用户内容]\n你好" in sends[1][1]
    assert "@work" not in sends[1][1].split("[用户内容]\n", 1)[1].split("\n\n", 1)[0]

    assert sends[2][0] == "orca_session_id:sess-work-1"
    assert "[用户内容]\n帮我看下" in sends[2][1]

    assert sends[3][0] == "orca_session_id:sess-personal-1"
    assert "[用户内容]\n查下进度" in sends[3][1]

    assert sends[4][0] == "orca_session_id:sess-newbot-1"
    assert "[用户内容]\n测试" in sends[4][1]
    assert state.get_route_session("bot:新Bot", "owner_u1") == "orca_session_id:sess-newbot-1"

    # Unknown bot hint in sent_texts
    unknown_hints = [t for t in sent_texts if "未找到名为 @不存在测试 的 Bot" in t]
    assert len(unknown_hints) == 1
    assert "@assistant（默认）" in unknown_hints[0]
    assert "@work" in unknown_hints[0]
    assert "@新Bot" in unknown_hints[0]

    # Attachment + @work
    assert sends[5][0] == "orca_session_id:sess-work-1"
    assert "[用户内容]\n存调研资料" in sends[5][1]
    assert "report.txt" in sends[5][1]
    assert "[已解密保存的本地附件]" in sends[5][1]

    state.close()
