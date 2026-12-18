from __future__ import annotations

import base64
import json
import stat
from pathlib import Path

import httpx

from wechat_orca_bridge import ILINK_APP_ID, ILINK_CLIENT_VERSION
from wechat_orca_bridge.bridge import BridgeService
from wechat_orca_bridge.config import (
    AccountCredentials,
    create_default_config,
    load_account,
    save_account,
    seed_allow_from_if_empty,
)
from wechat_orca_bridge.ilink_client import ILinkClient, ITEM_TYPE_TEXT, MESSAGE_TYPE_BOT, MESSAGE_TYPE_USER, chunk_text
from wechat_orca_bridge.orca_runner import OrcaRunner
from wechat_orca_bridge.state import StateStore


def test_chunk_text_splits_cleanly() -> None:
    text = ("第一段内容。" * 20) + "\n\n" + ("第二段内容。" * 20)
    chunks = chunk_text(text, limit=180)
    assert len(chunks) >= 2
    assert all(len(c) <= 180 for c in chunks)
    assert "".join(c.replace("\n", "") for c in chunks).replace(" ", "") == text.replace("\n", "").replace(" ", "")


def test_qr_login_flow_with_redirect_and_pin(tmp_path: Path) -> None:
    calls: list[tuple[str, str, dict | None]] = []
    poll_step = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_step
        url = str(request.url)
        if "/ilink/bot/get_bot_qrcode" in url:
            assert "Authorization" not in request.headers
            assert request.headers["AuthorizationType"] == "ilink_bot_token"
            assert request.headers["iLink-App-Id"] == ILINK_APP_ID
            assert request.headers["iLink-App-ClientVersion"] == str(ILINK_CLIENT_VERSION)
            uin = base64.b64decode(request.headers["X-WECHAT-UIN"]).decode("utf-8")
            assert uin.isdigit()
            body = json.loads(request.content)
            assert body == {"local_token_list": []}
            calls.append(("POST", url, body))
            return httpx.Response(
                200,
                json={"qrcode": "qr_token_1", "qrcode_img_content": "https://qr.example/1"},
            )

        if "/ilink/bot/get_qrcode_status" in url:
            assert "Authorization" not in request.headers
            assert "X-WECHAT-UIN" not in request.headers
            calls.append(("GET", url, None))
            poll_step += 1
            if poll_step == 1:
                return httpx.Response(200, json={"status": "wait"})
            if poll_step == 2:
                return httpx.Response(200, json={"status": "scaned_but_redirect", "redirect_host": "idc2.ilink.test"})
            if poll_step == 3:
                assert "idc2.ilink.test" in url
                return httpx.Response(200, json={"status": "need_verifycode"})
            if poll_step == 4:
                assert "verify_code=8842" in url
                return httpx.Response(
                    200,
                    json={
                        "status": "confirmed",
                        "bot_token": "bot-tok-secret",
                        "ilink_bot_id": "bot-id-99",
                        "ilink_user_id": "owner_wx@im.wechat",
                        "baseurl": "https://idc2.ilink.test",
                    },
                )
        return httpx.Response(404)

    client = ILinkClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    creds = client.login_with_qr(
        read_verify_code=lambda _prompt: "8842",
        sleep_fn=lambda _s: None,
    )
    assert creds.bot_token == "bot-tok-secret"
    assert creds.ilink_bot_id == "bot-id-99"
    assert creds.ilink_user_id == "owner_wx@im.wechat"
    assert creds.base_url == "https://idc2.ilink.test"

    # Verify 0600 account persistence and allow_from auto-seeding
    acc_path = save_account(creds, tmp_path / "account.json")
    assert stat.S_IMODE(acc_path.stat().st_mode) == 0o600
    loaded = load_account(acc_path)
    assert loaded == creds

    cfg, seeded = seed_allow_from_if_empty(
        creds.ilink_user_id,
        config_path=tmp_path / "config.toml",
        data_dir=tmp_path / "data",
    )
    assert seeded is True
    assert cfg.allow_from == ["owner_wx@im.wechat"]


def test_bridge_cursor_dedup_allowlist_and_cooldown(tmp_path: Path) -> None:
    cfg = create_default_config(data_dir=tmp_path / "data")
    # Initially allow_from is empty -> fail-closed!
    assert cfg.is_user_allowed("owner_1") is False

    cfg.allow_from = ["owner_1"]
    state = StateStore(tmp_path / "data" / "state.db")
    account = AccountCredentials(
        bot_token="bot-tok",
        ilink_bot_id="bot-1",
        ilink_user_id="owner_1",
        base_url="https://ilink.example.test",
    )

    sent_payloads: list[dict] = []
    poll_batches = [
        {
            "ret": 0,
            "get_updates_buf": "cursor_1",
            "msgs": [
                # Unauthorized user -> dropped
                {
                    "message_id": 100,
                    "seq": 1,
                    "from_user_id": "stranger_99",
                    "message_type": MESSAGE_TYPE_USER,
                    "context_token": "ctx-stranger",
                    "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "/help"}}],
                },
                # Bot echo -> dropped
                {
                    "message_id": 101,
                    "seq": 2,
                    "from_user_id": "owner_1",
                    "message_type": MESSAGE_TYPE_BOT,
                    "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "echo"}}],
                },
                # Valid user message
                {
                    "message_id": 102,
                    "seq": 3,
                    "from_user_id": "owner_1",
                    "message_type": MESSAGE_TYPE_USER,
                    "context_token": "ctx-owner-1",
                    "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "/help"}}],
                },
            ],
        },
        # Duplicate message_id=102, empty get_updates_buf should NOT overwrite cursor_1
        {
            "ret": 0,
            "get_updates_buf": "",
            "msgs": [
                {
                    "message_id": 102,
                    "seq": 3,
                    "from_user_id": "owner_1",
                    "message_type": MESSAGE_TYPE_USER,
                    "context_token": "ctx-owner-1",
                    "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": "/help"}}],
                },
            ],
        },
        # -14 stale token cooldown
        {"ret": 0, "errcode": -14, "errmsg": "session timeout"},
    ]
    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        url = str(request.url)
        if url.endswith("/ilink/bot/getupdates"):
            assert request.headers["Authorization"] == "Bearer bot-tok"
            body = json.loads(request.content)
            assert "base_info" in body
            resp_data = poll_batches[call_idx]
            call_idx += 1
            return httpx.Response(200, json=resp_data)
        if url.endswith("/ilink/bot/sendmessage"):
            sent_payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"ret": 0})
        return httpx.Response(404)

    client = ILinkClient(
        base_url="https://ilink.example.test",
        token="bot-tok",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    now_clock = [1_000_000]
    sleeps: list[float] = []
    bridge = BridgeService(
        account=account,
        config=cfg,
        state=state,
        client=client,
        orca=OrcaRunner(run_cmd=lambda *a, **kw: None),  # not called for /help
        async_dispatch=False,
        sleep_fn=lambda s: sleeps.append(s),
        now_ms_fn=lambda: now_clock[0],
    )

    # Poll 1: processes 1 valid /help message, skips stranger & bot echo
    assert bridge.poll_once() == 1
    assert state.get_cursor() == "cursor_1"
    assert state.get_context_token("owner_1")[0] == "ctx-owner-1"
    assert state.get_context_token("stranger_99") is None
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["msg"]["context_token"] == "ctx-owner-1"

    # Poll 2: duplicate msg 102 is skipped, cursor_1 preserved
    assert bridge.poll_once() == 0
    assert state.get_cursor() == "cursor_1"
    assert len(sent_payloads) == 1

    # Poll 3: -14 sets 1 hour cooldown
    assert bridge.poll_once() == 0
    assert state.get_cooldown_until_ms() == 1_000_000 + 3600 * 1000

    # Poll 4: while in cooldown, does NOT call getupdates, sleeps instead
    assert bridge.poll_once() == 0
    assert call_idx == 3
    assert sleeps == [60.0]

    state.close()
