from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from wechat_orca_bridge.config import WeComBotConfig
from wechat_orca_bridge.crypto import (
    aes_256_cbc_decrypt,
    parse_wecom_aes_key,
)
from wechat_orca_bridge.wecom_media import WeComMediaDownloader
from wechat_orca_bridge.wecom_protocol import (
    CMD_RESPOND_MSG,
    CMD_SEND_MSG,
    CMD_SUBSCRIBE,
    WeComMediaDescriptor,
    build_ping_frame,
    build_send_msg_frame,
    build_stream_reply_frame,
    build_stream_reply_frames,
    build_subscribe_frame,
    build_welcome_frame,
    parse_chat_type,
    parse_event_callback,
    parse_msg_callback,
    strip_bot_mentions,
)


def _aes_256_cbc_encrypt(plaintext: bytes, key: bytes) -> bytes:
    pad_len = 32 - (len(plaintext) % 32)
    padded = plaintext + bytes([pad_len]) * pad_len
    cipher = Cipher(algorithms.AES(key), modes.CBC(key[:16]))
    encryptor = cipher.encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def test_build_outbound_frames_and_secret_redaction() -> None:
    sub = build_subscribe_frame("bot-id-1", "super-secret", req_id="req-sub")
    assert sub == {
        "cmd": CMD_SUBSCRIBE,
        "headers": {"req_id": "req-sub"},
        "body": {"bot_id": "bot-id-1", "secret": "super-secret"},
    }

    ping = build_ping_frame(req_id="req-ping")
    assert ping == {"cmd": "ping", "headers": {"req_id": "req-ping"}}

    reply = build_stream_reply_frame("req-1", "处理中", stream_id="s-1", finish=False)
    assert reply["cmd"] == CMD_RESPOND_MSG
    assert reply["headers"]["req_id"] == "req-1"
    assert reply["body"] == {
        "msgtype": "stream",
        "stream": {"id": "s-1", "finish": False, "content": "处理中"},
    }

    # Same stream id is reused for first chunk; extra chunks get unique ids.
    frames = build_stream_reply_frames("req-1", "x" * 450, stream_id="s-1", chunk_limit=200)
    assert len(frames) >= 3
    assert frames[0]["body"]["stream"]["id"] == "s-1"
    assert frames[0]["headers"]["req_id"] == "req-1"
    assert frames[0]["body"]["stream"]["finish"] is True
    assert len({f["body"]["stream"]["id"] for f in frames[1:]}) == len(frames) - 1

    welcome = build_welcome_frame("req-w", "欢迎")
    assert welcome["cmd"] == "aibot_respond_welcome_msg"
    assert welcome["body"] == {"msgtype": "text", "text": {"content": "欢迎"}}

    push_single = build_send_msg_frame("user-1", "hello", chat_type="single", req_id="req-p1")
    assert push_single["cmd"] == CMD_SEND_MSG
    assert push_single["body"] == {
        "chatid": "user-1",
        "msgtype": "markdown",
        "markdown": {"content": "hello"},
        "chat_type": 1,
    }
    push_group = build_send_msg_frame("chat-1", "日报", chat_type=2)
    assert push_group["body"]["chat_type"] == 2
    assert "chat_type" not in build_send_msg_frame("x", "y")["body"]
    assert parse_chat_type("group") == 2
    assert parse_chat_type("single") == 1
    with pytest.raises(ValueError):
        parse_chat_type("channel")

    bot = WeComBotConfig(name="personal", bot_id="b1", secret="TOPSECRET-VALUE")
    assert "TOPSECRET-VALUE" not in repr(bot)
    assert bot.secret_source() == "config"


def test_strip_bot_mentions() -> None:
    preserve = ["assistant", "work", "strategy"]

    # Official group example: unknown placeholder @RobotA is stripped.
    assert (
        strip_bot_mentions(
            "@RobotA hello robot",
            preserve_at_names=preserve,
            strip_leading_unmatched_at=True,
        )
        == "hello robot"
    )

    # Configured mention name is stripped even in single chat.
    assert strip_bot_mentions("@小助手 你好", mention_names=["小助手"]) == "你好"
    assert strip_bot_mentions("请 @小助手 帮我看", mention_names=["小助手"]) == "请 帮我看"

    # A leading @ that matches a configured route bot name is preserved in group chat.
    assert (
        strip_bot_mentions(
            "@work /work 帮我看下",
            preserve_at_names=preserve,
            strip_leading_unmatched_at=True,
        )
        == "@work /work 帮我看下"
    )
    assert strip_bot_mentions("普通消息") == "普通消息"


def test_parse_text_callbacks_single_and_group() -> None:
    single_frame = {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": "req-100"},
        "body": {
            "msgid": "msg-1",
            "aibotid": "bot-1",
            "chattype": "single",
            "from": {"userid": "u_owner"},
            "msgtype": "text",
            "text": {"content": "帮我查下日程"},
            "compat_info": {"source": "ai_assistant"},
        },
    }
    msg = parse_msg_callback(single_frame, bot_name="personal")
    assert msg.msg_id == "msg-1"
    assert msg.dedup_key == "wecom:personal:msg-1"
    assert msg.req_id == "req-100"
    assert msg.chat_type == "single"
    assert msg.chat_id == ""
    assert msg.from_user_id == "u_owner"
    assert msg.source == "ai_assistant"
    assert msg.text == "帮我查下日程"
    assert msg.combined_text == "帮我查下日程"
    assert msg.extracted is not None
    assert msg.extracted.from_user_id == "u_owner"

    group_frame = {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": "req-101"},
        "body": {
            "msgid": "msg-2",
            "aibotid": "bot-1",
            "chatid": "chat-group-1",
            "chattype": "group",
            "from": {"userid": "u_owner"},
            "msgtype": "text",
            "text": {"content": "@assistant 查下进度"},
        },
    }
    group = parse_msg_callback(
        group_frame,
        bot_name="personal",
        preserve_at_names=["assistant", "work"],
    )
    assert group.chat_type == "group"
    assert group.chat_id == "chat-group-1"
    # @assistant is a configured route bot name, so it is preserved for routing.
    assert group.text == "@assistant 查下进度"

    group2 = parse_msg_callback(
        {
            **group_frame,
            "body": {
                **group_frame["body"],
                "msgid": "msg-3",
                "text": {"content": "@RobotA hello robot"},
            },
        },
        bot_name="personal",
        preserve_at_names=["assistant", "work"],
    )
    assert group2.text == "hello robot"


def test_parse_mixed_voice_and_media_failure(tmp_path: Path) -> None:
    calls: list[WeComMediaDescriptor] = []

    class FakeSaver:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        def save_media(self, descriptor, *, msg_id, inbox_dir, date_str=None, index=0):
            calls.append(descriptor)
            if self.fail:
                raise RuntimeError("download timeout")
            p = Path(inbox_dir) / (date_str or "today") / f"{msg_id}_{index}_{descriptor.kind}.bin"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"data")
            from wechat_orca_bridge.ilink_client import ITEM_TYPE_IMAGE, InboundMediaFile

            return InboundMediaFile(item_type=ITEM_TYPE_IMAGE, path=p, filename=p.name)

    mixed_frame = {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": "req-mixed"},
        "body": {
            "msgid": "msg-mixed",
            "aibotid": "bot-1",
            "chatid": "chat-group-1",
            "chattype": "group",
            "from": {"userid": "u_owner"},
            "msgtype": "mixed",
            "create_time": 1765939200,
            "mixed": {
                "msg_item": [
                    {"msgtype": "text", "text": {"content": "@小助手 看看这个"}},
                    {"msgtype": "image", "image": {"url": "https://media.example/img", "aeskey": "a2V5"}},
                ]
            },
        },
    }
    msg = parse_msg_callback(
        mixed_frame,
        bot_name="personal",
        inbox_dir=tmp_path / "inbox",
        media_saver=FakeSaver(),
        mention_names=["小助手"],
    )
    assert msg.text == "看看这个"
    assert len(msg.media_files) == 1
    assert msg.media_files[0].path.exists()
    assert calls[0].kind == "image"
    assert calls[0].url == "https://media.example/img"
    assert msg.media_errors == []
    # create_time is seconds -> date folder derived from it.
    assert "2025-12-17" in str(msg.media_files[0].path) or "2026-12-17" in str(msg.media_files[0].path)

    failing = parse_msg_callback(
        {**mixed_frame, "body": {**mixed_frame["body"], "msgid": "msg-mixed-fail"}},
        bot_name="personal",
        inbox_dir=tmp_path / "inbox",
        media_saver=FakeSaver(fail=True),
        mention_names=["小助手"],
    )
    assert failing.text == "看看这个"
    assert failing.media_files == []
    assert failing.media_errors and "download timeout" in failing.media_errors[0]

    voice_frame = {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": "req-voice"},
        "body": {
            "msgid": "msg-voice",
            "aibotid": "bot-1",
            "chattype": "single",
            "from": {"userid": "u_owner"},
            "msgtype": "voice",
            "voice": {"content": "重点看定价策略"},
        },
    }
    voice = parse_msg_callback(voice_frame, bot_name="personal")
    assert voice.voice_texts == ["重点看定价策略"]
    assert voice.combined_text == "[语音转文字] 重点看定价策略"


def test_parse_event_callbacks() -> None:
    enter = {
        "cmd": "aibot_event_callback",
        "headers": {"req_id": "req-e1"},
        "body": {
            "msgid": "m-e1",
            "create_time": 1700000000,
            "aibotid": "bot-1",
            "chattype": "single",
            "from": {"userid": "u1"},
            "msgtype": "event",
            "event": {"eventtype": "enter_chat"},
        },
    }
    ev = parse_event_callback(enter, bot_name="personal")
    assert ev.event_type == "enter_chat"
    assert ev.req_id == "req-e1"
    assert ev.from_user_id == "u1"
    assert ev.create_time_ms == 1700000000000

    disconnected = parse_event_callback(
        {
            "cmd": "aibot_event_callback",
            "headers": {"req_id": "req-e2"},
            "body": {
                "msgid": "m-e2",
                "aibotid": "bot-1",
                "msgtype": "event",
                "event": {"eventtype": "disconnected_event"},
            },
        },
        bot_name="personal",
    )
    assert disconnected.event_type == "disconnected_event"


def test_aes_256_cbc_media_download_and_decrypt(tmp_path: Path) -> None:
    key = bytes(range(32))
    key_b64 = base64.b64encode(key).decode("ascii")
    key_hex = key.hex()
    png_plain = b"\x89PNG\r\n\x1a\n" + b"wecom-image-payload"
    pdf_plain = b"%PDF-1.7 wecom file payload"
    mp4_plain = b"\x00\x00\x00\x18ftypmp42wecom"

    encrypted = {
        "/img": _aes_256_cbc_encrypt(png_plain, key),
        "/file": _aes_256_cbc_encrypt(pdf_plain, key),
        "/video": _aes_256_cbc_encrypt(mp4_plain, key),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        for suffix, body in encrypted.items():
            if str(request.url).endswith(suffix):
                return httpx.Response(200, content=body)
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    downloader = WeComMediaDownloader(http_client=http)
    inbox = tmp_path / "inbox"

    img = downloader.save_media(
        WeComMediaDescriptor(kind="image", url="https://media.example/img", aeskey=key_b64),
        msg_id="msg-1",
        inbox_dir=inbox,
        date_str="2026-12-17",
    )
    assert img.path == inbox / "2026-12-17" / "msg-1_image.png"
    assert img.path.read_bytes() == png_plain

    doc = downloader.save_media(
        WeComMediaDescriptor(
            kind="file",
            url="https://media.example/file",
            aeskey=key_hex,
            filename="../../report.pdf",
        ),
        msg_id="msg-1",
        inbox_dir=inbox,
        date_str="2026-12-17",
    )
    assert doc.path.name == "msg-1_report.pdf"
    assert doc.path.read_bytes() == pdf_plain

    vid = downloader.save_media(
        WeComMediaDescriptor(kind="video", url="https://media.example/video", aeskey=key_b64),
        msg_id="msg-2",
        inbox_dir=inbox,
        date_str="2026-12-17",
        index=1,
    )
    assert vid.path.suffix == ".mp4"
    assert vid.path.read_bytes() == mp4_plain


def test_parse_wecom_aeskey_and_unpad_errors() -> None:
    key = bytes(range(32))
    assert parse_wecom_aes_key(base64.b64encode(key).decode()) == key
    assert parse_wecom_aes_key(key.hex()) == key
    with pytest.raises(ValueError):
        parse_wecom_aes_key("short")
    ciphertext = _aes_256_cbc_encrypt(b"hello", key)
    assert aes_256_cbc_decrypt(ciphertext, key) == b"hello"
    with pytest.raises(ValueError):
        aes_256_cbc_decrypt(b"not-multiple", key)
    with pytest.raises(ValueError):
        aes_256_cbc_decrypt(ciphertext, b"short")
