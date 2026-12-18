from __future__ import annotations

import json
from pathlib import Path

import httpx

from wechat_orca_bridge.config import AccountCredentials, create_default_config
from wechat_orca_bridge.http_api import NotifyDispatcher, start_http_server
from wechat_orca_bridge.ilink_client import ILinkClient
from wechat_orca_bridge.state import StateStore


def test_http_notify_api_auth_and_send(tmp_path: Path) -> None:
    cfg = create_default_config(data_dir=tmp_path / "data")
    cfg.allow_from = ["owner_wx"]
    cfg.http_api.port = 0  # ephemeral port
    cfg.http_api.bearer_token = "secret-bearer-token"

    state = StateStore(tmp_path / "data" / "state.db")
    state.set_context_token("owner_wx", "ctx-latest-777")
    account = AccountCredentials("bot-tok", "bot-id-1", "owner_wx", base_url="https://ilink.example.test")

    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/ilink/bot/sendmessage"):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ret": 0})
        return httpx.Response(404)

    dispatcher = NotifyDispatcher(
        account,
        cfg,
        state,
        client_factory=lambda: ILinkClient(
            base_url=account.base_url,
            token=account.bot_token,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        ),
    )

    server, _thread = start_http_server(cfg, account, dispatcher)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with httpx.Client() as http:
            # 1. /health
            h = http.get(f"{base}/health")
            assert h.status_code == 200
            assert h.json()["ok"] is True

            # 2. Unauthorized /send
            unauth = http.post(f"{base}/send", json={"text": "hi"})
            assert unauth.status_code == 401

            wrong = http.post(
                f"{base}/send",
                headers={"Authorization": "Bearer wrong-token"},
                json={"text": "hi"},
            )
            assert wrong.status_code == 401

            # 3. Forbidden recipient not in allow_from
            forbid = http.post(
                f"{base}/send",
                headers={"Authorization": "Bearer secret-bearer-token"},
                json={"to": "someone_else", "text": "hi"},
            )
            assert forbid.status_code == 403

            # 4. Authorized send (omitting 'to' defaults to sole allow_from user and uses cached context_token)
            ok = http.post(
                f"{base}/send",
                headers={"Authorization": "Bearer secret-bearer-token"},
                json={"text": "异步任务已完成"},
            )
            assert ok.status_code == 200
            body = ok.json()
            assert body["ok"] is True
            assert body["to"] == "owner_wx"
            assert body["used_context_token"] is True
    finally:
        server.shutdown()
        server.server_close()
        state.close()

    assert len(sent) == 1
    assert sent[0]["msg"]["to_user_id"] == "owner_wx"
    assert sent[0]["msg"]["context_token"] == "ctx-latest-777"
    assert sent[0]["msg"]["item_list"][0]["text_item"]["text"] == "异步任务已完成"
