from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from wechat_orca_bridge.config import (
    FeishuBotConfig,
    FeishuConfig,
    FeishuUserRouteConfig,
    create_default_config,
    load_or_init_config,
)
from wechat_orca_bridge.feishu_client import FeishuApiClient, FeishuApiError
from wechat_orca_bridge.feishu_media import FeishuMediaDownloader
from wechat_orca_bridge.feishu_protocol import (
    FeishuMediaDescriptor,
    FeishuMention,
    FeishuReplyTarget,
    build_post_content,
    build_text_content,
    parse_message_receive_event,
    resolve_receive_id_type,
    resolve_reply_target,
    strip_feishu_mentions,
)
from wechat_orca_bridge.feishu_service import validate_feishu_config
from wechat_orca_bridge.ilink_client import ITEM_TYPE_VOICE
from wechat_orca_bridge.router import (
    build_agent_prompt,
    resolve_feishu_binding,
    resolve_feishu_inbound_route,
)


def _event(
    *,
    msg_id: str = "om_1",
    event_id: str = "evt_1",
    chat_id: str = "oc_chat_1",
    chat_type: str = "p2p",
    message_type: str = "text",
    content: dict | str | None = None,
    text: str | None = None,
    mentions: list | None = None,
    open_id: str = "ou_owner",
    user_id: str = "uid_owner",
    union_id: str = "on_owner",
    sender_type: str = "user",
    create_time: str = "1765939200123",
    app_id: str = "cli_test",
    thread_id: str | None = None,
    root_id: str | None = None,
    parent_id: str | None = None,
) -> dict:
    if content is None:
        content = {"text": text or ""}
    message: dict = {
        "message_id": msg_id,
        "create_time": create_time,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "message_type": message_type,
        "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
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
            "event_id": event_id,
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


def test_feishu_config_loading_env_and_example(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("FEISHU_"):
            monkeypatch.delenv(key, raising=False)

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[feishu]
enabled = true
base_url = "https://open.feishu.cn"
heartbeat_interval_sec = 15
ack_message = "稍等"
text_chunk_limit = 1500

[[feishu.bots]]
name = "personal"
app_id = "cli_personal"
app_secret_env = "TEST_FEISHU_SECRET_P"
orca_bot = "assistant"
mention_names = ["assistant-bot", "assistant-alias"]
allow_users = ["ou_owner", "uid_owner"]
ack_message = "收到"
welcome_message = "hi"
bot_open_id = "ou_bot_personal"

[[feishu.bots.user_routes]]
open_id = "ou_user2"
orca_bot = "work"
agent = "codex"

[[feishu.bots]]
name = "work"
app_id = "cli_work"
app_secret_env = "TEST_FEISHU_SECRET_W"
route = "work"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_FEISHU_SECRET_P", "secret-from-env-p")
    monkeypatch.setenv("TEST_FEISHU_SECRET_W", "secret-from-env-w")

    cfg = load_or_init_config(config_path=cfg_path, data_dir=tmp_path / "data")
    assert cfg.feishu.enabled is True
    assert cfg.feishu.base_url == "https://open.feishu.cn"
    assert cfg.feishu.heartbeat_interval_sec == 15.0
    assert cfg.feishu.ack_message == "稍等"
    assert cfg.feishu.text_chunk_limit == 1500
    assert [b.name for b in cfg.feishu.bots] == ["personal", "work"]
    p, w = cfg.feishu.bots
    assert p.app_id == "cli_personal"
    assert p.resolve_app_id() == "cli_personal"
    assert p.resolve_app_secret() == "secret-from-env-p"
    assert p.secret_source() == "env:TEST_FEISHU_SECRET_P"
    assert "secret-from-env-p" not in repr(p)
    assert p.orca_bot == "assistant"
    assert p.mention_names == ["assistant-bot", "assistant-alias"]
    assert p.allow_users == ["ou_owner", "uid_owner"]
    assert p.ack_message == "收到"
    assert p.welcome_message == "hi"
    assert p.bot_open_id == "ou_bot_personal"
    assert len(p.user_routes) == 1
    assert p.user_routes[0].userid == "ou_user2"
    assert p.user_routes[0].orca_bot == "work"
    assert p.user_routes[0].agent == "codex"
    assert p.find_user_route("ou_user2") is not None
    assert p.find_user_route("OU_USER2") is not None
    assert p.find_user_route(["ou_other", "ou_user2"]) is not None
    assert p.find_user_route("missing") is None
    assert p.is_user_allowed(["ou_owner"]) is True
    assert p.is_user_allowed(["uid_owner", "ou_other"]) is True
    assert p.is_user_allowed(["stranger"]) is False
    assert w.route == "work"
    assert w.resolve_app_secret() == "secret-from-env-w"

    errors, warnings = validate_feishu_config(cfg)
    assert errors == []
    assert warnings == []

    # Env-only fallback when there is no [feishu] section.
    env_cfg_path = tmp_path / "env-only.toml"
    env_cfg_path.write_text("allow_from = []\n", encoding="utf-8")
    monkeypatch.setenv("FEISHU_APP_ID", "env-app-id")
    monkeypatch.setenv("FEISHU_APP_SECRET", "env-app-secret")
    monkeypatch.setenv("FEISHU_BOT_NAME", "envbot")
    monkeypatch.setenv("FEISHU_ORCA_BOT", "assistant")
    monkeypatch.setenv("FEISHU_MENTION_NAMES", "小助手,assistant-alias")
    env_cfg = load_or_init_config(config_path=env_cfg_path, data_dir=tmp_path / "data2")
    assert env_cfg.feishu.enabled is True
    assert len(env_cfg.feishu.bots) == 1
    assert env_cfg.feishu.bots[0].name == "envbot"
    assert env_cfg.feishu.bots[0].app_id == "env-app-id"
    assert env_cfg.feishu.bots[0].resolve_app_secret() == "env-app-secret"
    assert env_cfg.feishu.bots[0].orca_bot == "assistant"
    assert env_cfg.feishu.bots[0].mention_names == ["小助手", "assistant-alias"]

    # config.example.toml must parse cleanly with env-provided secrets.
    example_src = Path(__file__).resolve().parents[1] / "config.example.toml"
    example_path = tmp_path / "example.toml"
    example_path.write_text(
        example_src.read_text(encoding="utf-8").replace(
            "~/.local/share/wechat-orca-bridge/inbox", str(tmp_path / "inbox")
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FEISHU_APP_SECRET_PERSONAL", "ex-fs-secret-1")
    monkeypatch.setenv("FEISHU_APP_SECRET_WORK", "ex-fs-secret-2")
    example_cfg = load_or_init_config(config_path=example_path, data_dir=tmp_path / "data3")
    assert example_cfg.feishu.enabled is True
    assert [b.name for b in example_cfg.feishu.bots] == ["personal", "work"]
    ex_errors, _ = validate_feishu_config(example_cfg)
    assert ex_errors == []


def test_parse_text_events_p2p_group_and_mentions() -> None:
    p2p = parse_message_receive_event(
        _event(msg_id="om_p2p", text="帮我查下日程"), bot_name="personal"
    )
    assert p2p.msg_id == "om_p2p"
    assert p2p.dedup_key == "feishu:personal:om_p2p"
    assert p2p.event_id == "evt_1"
    assert p2p.chat_type == "p2p"
    assert p2p.chat_id == "oc_chat_1"
    assert p2p.from_user_id == "ou_owner"
    assert p2p.sender_ids == ["ou_owner", "uid_owner", "on_owner"]
    assert p2p.sender_type == "user"
    assert p2p.message_type == "text"
    assert p2p.text == "帮我查下日程"
    assert p2p.combined_text == "帮我查下日程"
    assert p2p.create_time_ms == 1765939200123
    assert p2p.date_str and len(p2p.date_str) == 10
    assert p2p.extracted is not None
    assert p2p.extracted.from_user_id == "ou_owner"
    assert p2p.extracted.to_user_id == "oc_chat_1"
    assert p2p.extracted.text == "帮我查下日程"

    mention = {
        "key": "@_user_1",
        "name": "assistant-bot",
        "id": {"open_id": "ou_bot_personal", "user_id": "uid_bot"},
    }
    group_event = _event(
        msg_id="om_group",
        chat_id="oc_group",
        chat_type="group",
        content={"text": "@_user_1 帮我看下需求"},
        mentions=[mention],
    )
    by_name = parse_message_receive_event(
        group_event, bot_name="personal", mention_names=["assistant-bot"]
    )
    assert by_name.chat_type == "group"
    assert by_name.chat_id == "oc_group"
    assert by_name.text == "帮我看下需求"
    assert by_name.bot_mentioned is True
    assert by_name.mention_fallback is False

    # Matching by the bot's open_id works even when mention_names is not configured.
    by_open_id = parse_message_receive_event(
        group_event, bot_name="personal", bot_open_id="ou_bot_personal"
    )
    assert by_open_id.text == "帮我看下需求"
    assert by_open_id.bot_mentioned is True

    # Non-bot mentions are rendered as @name; residual placeholders never leak.
    two_mentions = [
        mention,
        {"key": "@_user_2", "name": "张三", "id": {"open_id": "ou_zhang"}},
    ]
    multi = parse_message_receive_event(
        _event(
            msg_id="om_group_2",
            chat_id="oc_group",
            chat_type="group",
            content={"text": "@_user_1 @_user_2 一起看"},
            mentions=two_mentions,
        ),
        bot_name="personal",
        bot_open_id="ou_bot_personal",
    )
    assert multi.text == "@张三 一起看"
    assert "@_user_" not in multi.text

    # Placeholder keys are replaced with boundary checks (@_user_1 vs @_user_10).
    boundary = strip_feishu_mentions(
        "@_user_10 @_user_1 hi",
        [
            FeishuMention(key="@_user_1", name="BOT"),
            FeishuMention(key="@_user_10", name="X"),
        ],
        bot_mention_keys={"@_user_1"},
    )
    assert boundary == "@X hi"

    # Group message without any mention is not treated as a bot mention.
    no_mention = parse_message_receive_event(
        _event(
            msg_id="om_group_3",
            chat_id="oc_group",
            chat_type="group",
            text="没人@我",
        ),
        bot_name="personal",
        bot_open_id="ou_bot_personal",
    )
    assert no_mention.bot_mentioned is False
    assert no_mention.text == "没人@我"

    # Without mention_names/open_id, Feishu's leading placeholder is stripped best-effort.
    fallback = parse_message_receive_event(group_event, bot_name="personal")
    assert fallback.bot_mentioned is True
    assert fallback.mention_fallback is True
    assert fallback.text == "帮我看下需求"

    # Thread-related message fields are parsed for reply anchoring.
    threaded = parse_message_receive_event(
        _event(
            msg_id="om_in_thread",
            chat_id="oc_group",
            chat_type="group",
            content={"text": "@_user_1 继续讨论"},
            mentions=[mention],
            thread_id="omt_123",
            root_id="om_root",
            parent_id="om_parent",
        ),
        bot_name="personal",
        bot_open_id="ou_bot_personal",
    )
    assert threaded.thread_id == "omt_123"
    assert threaded.root_id == "om_root"
    assert threaded.parent_id == "om_parent"

    # Missing message_id falls back to header.event_id for dedup.
    missing_id_event = _event(msg_id="", event_id="evt_fallback", text="hi")
    missing_id = parse_message_receive_event(missing_id_event, bot_name="personal")
    assert missing_id.msg_id == "evt_fallback"
    assert missing_id.dedup_key == "feishu:personal:evt_fallback"

    with pytest.raises(ValueError):
        parse_message_receive_event(
            {"header": {"event_type": "im.chat.updated_v1"}, "event": {}},
            bot_name="personal",
        )


def test_parse_post_media_and_sdk_event_object() -> None:
    mentions = [
        {"key": "@_user_1", "name": "assistant-bot", "id": {"open_id": "ou_bot"}},
        {"key": "@_user_2", "name": "李四", "id": {"open_id": "ou_li"}},
    ]
    post_content = {
        "title": "周报",
        "content": [
            [
                {"tag": "text", "text": "请看 "},
                {"tag": "at", "user_id": "@_user_1"},
                {"tag": "text", "text": " 和 "},
                {"tag": "at", "user_id": "@_user_2"},
            ],
            [{"tag": "img", "image_key": "img_v3_post"}],
        ],
    }
    post = parse_message_receive_event(
        _event(
            msg_id="om_post",
            chat_id="oc_group",
            chat_type="group",
            message_type="post",
            content=post_content,
            mentions=mentions,
        ),
        bot_name="personal",
        bot_open_id="ou_bot",
    )
    assert post.bot_mentioned is True
    assert "周报" in post.text
    assert "@李四" in post.text
    assert "请看" in post.text
    assert "@_user_" not in post.text
    assert "[图片]" in post.text
    assert len(post.media_descriptors) == 1
    assert post.media_descriptors[0].kind == "image"
    assert post.media_descriptors[0].file_key == "img_v3_post"
    assert post.media_descriptors[0].resource_type == "image"

    # Localized post payload (zh_cn wrapper) is accepted too.
    localized = parse_message_receive_event(
        _event(
            msg_id="om_post_zh",
            message_type="post",
            content={"zh_cn": {"title": "", "content": [[{"tag": "text", "text": "中文 post"}]]}},
        ),
        bot_name="personal",
    )
    assert localized.text == "中文 post"

    image = parse_message_receive_event(
        _event(msg_id="om_img", message_type="image", content={"image_key": "img_v3_1"}),
        bot_name="personal",
    )
    assert image.text == ""
    assert len(image.media_descriptors) == 1
    assert image.media_descriptors[0].kind == "image"
    assert image.media_descriptors[0].file_key == "img_v3_1"
    assert image.media_descriptors[0].resource_type == "image"

    file_msg = parse_message_receive_event(
        _event(
            msg_id="om_file",
            message_type="file",
            content={"file_key": "file_v3_1", "file_name": "../../report.pdf"},
        ),
        bot_name="personal",
    )
    assert file_msg.media_descriptors[0].kind == "file"
    assert file_msg.media_descriptors[0].file_key == "file_v3_1"
    assert file_msg.media_descriptors[0].resource_type == "file"
    assert file_msg.media_descriptors[0].filename == "../../report.pdf"

    audio = parse_message_receive_event(
        _event(
            msg_id="om_audio",
            message_type="audio",
            content={"file_key": "file_v3_audio", "duration": 3000},
        ),
        bot_name="personal",
    )
    assert audio.media_descriptors[0].kind == "audio"
    assert audio.media_descriptors[0].resource_type == "file"

    video = parse_message_receive_event(
        _event(
            msg_id="om_media",
            message_type="media",
            content={"file_key": "file_v3_video", "file_name": "demo.mp4", "duration": 5000},
        ),
        bot_name="personal",
    )
    assert video.media_descriptors[0].kind == "video"
    assert video.media_descriptors[0].filename == "demo.mp4"
    assert video.media_descriptors[0].resource_type == "file"

    # lark-oapi SDK event objects are accepted directly (as produced by EventDispatcherHandler).
    from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1
    from lark_oapi.core.json import JSON as LarkJSON

    sdk_obj = LarkJSON.unmarshal(
        json.dumps(_event(msg_id="om_sdk", text="sdk hello")), P2ImMessageReceiveV1
    )
    parsed_sdk = parse_message_receive_event(sdk_obj, bot_name="personal")
    assert parsed_sdk.msg_id == "om_sdk"
    assert parsed_sdk.text == "sdk hello"


def test_feishu_outbound_helpers() -> None:
    assert resolve_receive_id_type("p2p") == "open_id"
    assert resolve_receive_id_type("single") == "open_id"
    assert resolve_receive_id_type("open_id") == "open_id"
    assert resolve_receive_id_type("group") == "chat_id"
    assert resolve_receive_id_type("chat_id") == "chat_id"
    assert resolve_receive_id_type("user_id") == "user_id"
    assert resolve_receive_id_type(None, "oc_group") == "chat_id"
    assert resolve_receive_id_type(None, "ou_user") == "open_id"
    with pytest.raises(ValueError):
        resolve_receive_id_type("channel")

    assert json.loads(build_text_content("你好")) == {"text": "你好"}
    post = json.loads(build_post_content("第一行\n第二行", title="标题"))
    assert post["zh_cn"]["title"] == "标题"
    assert post["zh_cn"]["content"][0] == [{"tag": "text", "text": "第一行"}]
    assert post["zh_cn"]["content"][1] == [{"tag": "text", "text": "第二行"}]

    # Group replies target the triggering message with reply_in_thread=True;
    # existing thread messages anchor to the root message.
    p2p_inbound = parse_message_receive_event(_event(msg_id="om_p2p", text="hi"), bot_name="p")
    assert resolve_reply_target(p2p_inbound) == FeishuReplyTarget("om_p2p", False)

    group_inbound = parse_message_receive_event(
        _event(msg_id="om_group", chat_id="oc_g", chat_type="group", text="hi"),
        bot_name="p",
        bot_open_id="ou_bot",
    )
    assert resolve_reply_target(group_inbound) == FeishuReplyTarget("om_group", True)

    threaded_inbound = parse_message_receive_event(
        _event(
            msg_id="om_child",
            chat_id="oc_g",
            chat_type="group",
            text="hi",
            thread_id="omt_1",
            root_id="om_root",
            parent_id="om_parent",
        ),
        bot_name="p",
        bot_open_id="ou_bot",
    )
    assert resolve_reply_target(threaded_inbound) == FeishuReplyTarget("om_root", True)
    assert resolve_reply_target(
        threaded_inbound, thread_root_id="om_other"
    ) == FeishuReplyTarget("om_root", True)

    parent_only = parse_message_receive_event(
        _event(
            msg_id="om_child",
            chat_id="oc_g",
            chat_type="group",
            text="hi",
            thread_id="omt_1",
            parent_id="om_parent",
        ),
        bot_name="p",
        bot_open_id="ou_bot",
    )
    assert resolve_reply_target(parent_only) == FeishuReplyTarget("om_parent", True)

    thread_only = parse_message_receive_event(
        _event(
            msg_id="om_child",
            chat_id="oc_g",
            chat_type="group",
            text="hi",
            thread_id="omt_1",
        ),
        bot_name="p",
        bot_open_id="ou_bot",
    )
    assert resolve_reply_target(thread_only) == FeishuReplyTarget("om_child", True)
    assert resolve_reply_target(thread_only, thread_root_id="om_resolved") == FeishuReplyTarget(
        "om_resolved", True
    )


def test_feishu_api_token_cache_send_json_and_download() -> None:
    token_calls: list[dict] = []
    send_requests: list[dict] = []
    reply_requests: list[dict] = []
    list_requests: list[dict] = []
    resource_requests: list[httpx.Request] = []
    state = {"token_version": 0, "retry_done": False}
    clock = [1000.0]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path
        if url.endswith("/open-apis/auth/v3/tenant_access_token/internal"):
            body = json.loads(request.content)
            token_calls.append(body)
            state["token_version"] += 1
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "ok",
                    "tenant_access_token": f"t-token-{state['token_version']}",
                    "expire": 120,
                },
            )
        if path.endswith("/open-apis/bot/v3/info"):
            assert request.headers.get("Authorization") == f"Bearer t-token-{state['token_version']}"
            return httpx.Response(
                200,
                json={"code": 0, "msg": "ok", "bot": {"open_id": "ou_bot_123", "app_name": "assistant-bot"}},
            )
        if path.endswith("/open-apis/im/v1/messages") and request.method == "GET":
            list_requests.append(
                {
                    "url": url,
                    "query": dict(request.url.params),
                    "authorization": request.headers.get("Authorization"),
                }
            )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "success",
                    "data": {
                        "items": [
                            {"message_id": "om_thread_root", "thread_id": "omt_1"},
                            {"message_id": "om_thread_child", "thread_id": "omt_1"},
                        ],
                        "has_more": True,
                    },
                },
            )
        if path.endswith("/open-apis/im/v1/messages"):
            body = json.loads(request.content)
            send_requests.append(
                {
                    "url": url,
                    "authorization": request.headers.get("Authorization"),
                    "body": body,
                }
            )
            if body.get("content") == build_text_content("retry-me") and not state["retry_done"]:
                state["retry_done"] = True
                return httpx.Response(200, json={"code": 99991663, "msg": "tenant access token invalid"})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "success",
                    "data": {"message_id": f"om_out_{len(send_requests)}"},
                },
            )
        if path.endswith("/reply") and "/open-apis/im/v1/messages/" in path:
            body = json.loads(request.content)
            reply_message_id = path.split("/messages/", 1)[1].rsplit("/reply", 1)[0]
            reply_requests.append(
                {
                    "url": url,
                    "path": path,
                    "message_id": reply_message_id,
                    "authorization": request.headers.get("Authorization"),
                    "body": body,
                }
            )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "success",
                    "data": {"message_id": f"om_reply_{len(reply_requests)}"},
                },
            )
        if path.endswith("/open-apis/im/v1/messages/om_media/resources/img_v3_img"):
            resource_requests.append(request)
            return httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\npng-bytes",
                headers={"content-type": "image/png"},
            )
        if path.endswith("/open-apis/im/v1/messages/om_fail/resources/file_bad"):
            return httpx.Response(400, json={"code": 234001, "msg": "file not found"})
        return httpx.Response(404, json={"code": 404, "msg": "not found"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    api = FeishuApiClient(
        "cli_a",
        "secret-a",
        base_url="https://open.feishu.test",
        http_client=http,
        monotonic_fn=lambda: clock[0],
    )
    try:
        assert "secret-a" not in repr(api)

        # Token is fetched once and cached until expiry.
        assert api.get_tenant_access_token() == "t-token-1"
        assert api.get_tenant_access_token() == "t-token-1"
        assert len(token_calls) == 1
        assert token_calls[0] == {"app_id": "cli_a", "app_secret": "secret-a"}

        clock[0] += 59.0
        assert api.get_tenant_access_token() == "t-token-1"
        assert len(token_calls) == 1
        clock[0] += 2.0
        assert api.get_tenant_access_token() == "t-token-2"
        assert len(token_calls) == 2

        # Send message JSON structure + query param + bearer header.
        result = api.send_message(
            receive_id="oc_group",
            receive_id_type="chat_id",
            msg_type="text",
            content=build_text_content("hello"),
        )
        assert result["message_id"] == "om_out_1"
        req = send_requests[-1]
        assert "receive_id_type=chat_id" in req["url"]
        assert req["authorization"] == "Bearer t-token-2"
        assert req["body"] == {
            "receive_id": "oc_group",
            "msg_type": "text",
            "content": build_text_content("hello"),
        }
        assert json.loads(req["body"]["content"]) == {"text": "hello"}

        # send_text chunks long messages at chunk_limit (200 minimum segment).
        long_text = "a" * 450
        results = api.send_text(
            receive_id="ou_user",
            receive_id_type="open_id",
            text=long_text,
            chunk_limit=200,
        )
        assert len(results) == 3
        sent_chunks = [
            json.loads(r["body"]["content"])["text"]
            for r in send_requests[-3:]
        ]
        assert all(len(chunk) <= 200 for chunk in sent_chunks)
        assert "".join(sent_chunks) == long_text
        assert "receive_id_type=open_id" in send_requests[-1]["url"]
        assert send_requests[-1]["body"]["receive_id"] == "ou_user"

        # Invalid token response triggers a refresh + single retry.
        token_calls_before = len(token_calls)
        retried = api.send_message(
            receive_id="ou_user",
            receive_id_type="open_id",
            content=build_text_content("retry-me"),
        )
        assert retried["message_id"]
        assert len(token_calls) == token_calls_before + 1
        assert send_requests[-1]["authorization"] == f"Bearer t-token-{state['token_version']}"

        # Bot info returns top-level bot.open_id.
        info = api.get_bot_info()
        assert info["open_id"] == "ou_bot_123"

        # Reply message uses POST /open-apis/im/v1/messages/:message_id/reply
        # with the documented msg_type/content/reply_in_thread/uuid body.
        reply_result = api.reply_message(
            message_id="om_trigger",
            msg_type="text",
            content=build_text_content("threaded reply"),
            reply_in_thread=True,
            uuid="reply-uuid-1",
        )
        assert reply_result["message_id"] == "om_reply_1"
        rep = reply_requests[-1]
        assert rep["path"].endswith("/open-apis/im/v1/messages/om_trigger/reply")
        assert rep["message_id"] == "om_trigger"
        assert rep["authorization"].startswith("Bearer t-token-")
        assert rep["body"] == {
            "msg_type": "text",
            "content": build_text_content("threaded reply"),
            "reply_in_thread": True,
            "uuid": "reply-uuid-1",
        }

        # P2P replies explicitly disable reply_in_thread.
        api.reply_message(
            message_id="om_p2p_trigger",
            content=build_text_content("direct reply"),
            reply_in_thread=False,
        )
        assert reply_requests[-1]["message_id"] == "om_p2p_trigger"
        assert reply_requests[-1]["body"]["reply_in_thread"] is False

        # Long threaded replies split into chunks that all reply to the same
        # message_id with reply_in_thread=True.
        long_reply = "b" * 450
        reply_results = api.reply_text(
            message_id="om_long_trigger",
            text=long_reply,
            chunk_limit=200,
            reply_in_thread=True,
        )
        assert len(reply_results) == 3
        chunk_replies = reply_requests[-3:]
        assert all(r["message_id"] == "om_long_trigger" for r in chunk_replies)
        assert all(r["path"].endswith("/messages/om_long_trigger/reply") for r in chunk_replies)
        assert all(r["body"]["reply_in_thread"] is True for r in chunk_replies)
        reply_chunks = [json.loads(r["body"]["content"])["text"] for r in chunk_replies]
        assert all(len(chunk) <= 200 for chunk in reply_chunks)
        assert "".join(reply_chunks) == long_reply

        # Resolve a thread's root message via GET /im/v1/messages.
        assert api.get_thread_root_message_id("omt_1") == "om_thread_root"
        list_req = list_requests[-1]
        assert list_req["query"]["container_id_type"] == "thread"
        assert list_req["query"]["container_id"] == "omt_1"
        assert list_req["query"]["sort_type"] == "ByCreateTimeAsc"
        assert list_req["query"]["page_size"] == "1"
        assert api.get_thread_root_message_id("") == ""

        # Resource download uses message_id + file_key + type query.
        data, content_type = api.download_message_resource(
            message_id="om_media",
            file_key="img_v3_img",
            resource_type="image",
        )
        assert data.startswith(b"\x89PNG")
        assert content_type.startswith("image/png")
        res_req = resource_requests[-1]
        assert "type=image" in str(res_req.url)
        assert res_req.url.path.endswith("/im/v1/messages/om_media/resources/img_v3_img")

        with pytest.raises(FeishuApiError) as exc_info:
            api.download_message_resource(
                message_id="om_fail",
                file_key="file_bad",
                resource_type="file",
            )
        assert "file not found" in str(exc_info.value) or "234001" in str(exc_info.value)
    finally:
        http.close()


def test_feishu_media_downloader_saves_to_inbox(tmp_path: Path) -> None:
    png_plain = b"\x89PNG\r\n\x1a\n" + b"feishu-image"
    pdf_plain = b"%PDF-1.7 feishu file"
    audio_plain = b"OggS feishu audio"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path
        if url.endswith("/open-apis/auth/v3/tenant_access_token/internal"):
            return httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "t-media", "expire": 7200},
            )
        if path.endswith("/resources/img_1"):
            assert "type=image" in url
            return httpx.Response(200, content=png_plain, headers={"content-type": "image/png"})
        if path.endswith("/resources/file_1"):
            assert "type=file" in url
            return httpx.Response(200, content=pdf_plain, headers={"content-type": "application/pdf"})
        if path.endswith("/resources/audio_1"):
            return httpx.Response(200, content=audio_plain, headers={"content-type": "audio/opus"})
        return httpx.Response(404, json={"code": 404, "msg": "not found"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    api = FeishuApiClient(
        "cli_a",
        "secret-a",
        base_url="https://open.feishu.test",
        http_client=http,
    )
    downloader = FeishuMediaDownloader(api)
    inbox = tmp_path / "inbox"
    try:
        img = downloader.save_media(
            FeishuMediaDescriptor(kind="image", file_key="img_1", resource_type="image"),
            msg_id="om_9",
            inbox_dir=inbox,
            date_str="2026-12-17",
        )
        assert img.path == inbox / "2026-12-17" / "om_9_image.png"
        assert img.path.read_bytes() == png_plain

        doc = downloader.save_media(
            FeishuMediaDescriptor(
                kind="file",
                file_key="file_1",
                resource_type="file",
                filename="../../report.pdf",
            ),
            msg_id="om_9",
            inbox_dir=inbox,
            date_str="2026-12-17",
        )
        assert doc.path.name == "om_9_report.pdf"
        assert doc.path.read_bytes() == pdf_plain

        audio = downloader.save_media(
            FeishuMediaDescriptor(kind="audio", file_key="audio_1", resource_type="file"),
            msg_id="om_10",
            inbox_dir=inbox,
            date_str="2026-12-17",
        )
        assert audio.item_type == ITEM_TYPE_VOICE
        assert audio.path.name == "om_10_audio.opus"
        assert audio.path.read_bytes() == audio_plain

        with pytest.raises(FeishuApiError):
            downloader.save_media(
                FeishuMediaDescriptor(kind="file", file_key="missing", resource_type="file"),
                msg_id="om_bad",
                inbox_dir=inbox,
                date_str="2026-12-17",
            )
    finally:
        http.close()


def test_feishu_multi_bot_and_user_routing(tmp_path: Path) -> None:
    personal = FeishuBotConfig(
        name="personal",
        app_id="cli_p",
        app_secret="secret-p",
        orca_bot="assistant",
        user_routes=[
            FeishuUserRouteConfig(userid="ou_user2", orca_bot="work"),
            FeishuUserRouteConfig(userid="uid_strategy", route="strategy"),
        ],
    )
    work = FeishuBotConfig(
        name="work",
        app_id="cli_w",
        app_secret="secret-w",
        orca_bot="work",
        agent="antigravity",
    )
    cfg = create_default_config(data_dir=tmp_path / "data")
    cfg.feishu = FeishuConfig(enabled=True, bots=[personal, work])

    assert resolve_feishu_binding(cfg, personal, "ou_owner").bot_name == "assistant"
    assert resolve_feishu_binding(cfg, personal, "ou_owner").name == "default"
    user2_route = resolve_feishu_binding(cfg, personal, ["ou_user2", "uid_user2"])
    assert user2_route.bot_name == "work"
    assert user2_route.name == "work"
    # user_routes can match any sender identifier (e.g. secondary user_id).
    strategy_route = resolve_feishu_binding(cfg, personal, ["ou_other", "uid_strategy"])
    assert strategy_route.name == "strategy"
    assert strategy_route.target_type == "worktree"

    custom = FeishuBotConfig(
        name="custom", app_id="cli_c", app_secret="secret-c", orca_bot="自定义Bot", agent="codex"
    )
    resolved_custom = resolve_feishu_binding(cfg, custom, ["ou_1"])
    assert resolved_custom.name == "bot:自定义Bot"
    assert resolved_custom.bot_name == "自定义Bot"
    assert resolved_custom.agent == "codex"

    res = resolve_feishu_inbound_route("帮我规划周末", cfg, personal, ["ou_user2", "uid_user2"])
    assert res.match is not None
    assert res.match.route.bot_name == "work"
    assert res.match.matched_by == "binding"
    assert res.match.body_text == "帮我规划周末"

    res_owner = resolve_feishu_inbound_route("查下日程", cfg, personal, ["ou_owner"])
    assert res_owner.match is not None
    assert res_owner.match.route.bot_name == "assistant"

    res_prefix = resolve_feishu_inbound_route("/assistant 查日程", cfg, work, ["ou_owner"])
    assert res_prefix.match is not None
    assert res_prefix.match.route.name == "default"
    assert res_prefix.match.body_text == "查日程"
    assert res_prefix.match.matched_by == "prefix"

    res_strategy = resolve_feishu_inbound_route("/strategy 归档资料", cfg, work, ["ou_owner"])
    assert res_strategy.match is not None
    assert res_strategy.match.route.name == "strategy"
    assert res_strategy.match.body_text == "归档资料"

    res_at = resolve_feishu_inbound_route("@work 看下需求", cfg, personal, ["ou_owner"])
    assert res_at.match is not None
    assert res_at.match.route.name == "work"
    assert res_at.match.body_text == "看下需求"
    assert res_at.match.matched_by in {"prefix", "at_bot"}

    class RecordingBots:
        def list_bots(self) -> list[dict]:
            return [
                {"id": "b1", "name": "assistant", "agent": "claude", "paused": False},
                {"id": "b2", "name": "work", "agent": "antigravity", "paused": False},
                {"id": "b3", "name": "新Bot", "agent": "codex", "paused": False},
            ]

    orca = RecordingBots()
    res_dyn = resolve_feishu_inbound_route(
        "@新Bot 测试", cfg, personal, ["ou_owner"], list_bots_fn=orca.list_bots
    )
    assert res_dyn.match is not None
    assert res_dyn.match.route.name == "bot:新Bot"
    assert res_dyn.match.route.bot_name == "新Bot"
    assert res_dyn.match.route.agent == "codex"
    assert res_dyn.match.body_text == "测试"

    res_unknown = resolve_feishu_inbound_route(
        "@不存在测试 你好", cfg, personal, ["ou_owner"], list_bots_fn=orca.list_bots
    )
    assert res_unknown.match is None
    assert "/assistant" in res_unknown.hint_text

    inbound = parse_message_receive_event(
        _event(msg_id="om_prompt", text="查下日程"), bot_name="personal"
    )
    prompt = build_agent_prompt(
        inbound.extracted,
        res_owner.match,
        cfg,
        platform="Feishu",
        push_hint="POST http://127.0.0.1:8789/feishu/send",
    )
    assert "[Feishu Bridge 入站消息]" in prompt
    assert "飞书用户 ID: ou_owner" in prompt
    assert "/feishu/send" in prompt
    assert "飞书" in prompt
    assert "[用户内容]\n查下日程" in prompt
