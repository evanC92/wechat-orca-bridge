from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from wechat_orca_bridge.crypto import (
    aes_ecb_decrypt,
    aes_ecb_encrypt,
    aes_ecb_padded_size,
    parse_cdn_aes_key,
)
from wechat_orca_bridge.ilink_client import (
    ILinkClient,
    ILinkError,
    ITEM_TYPE_FILE,
    ITEM_TYPE_IMAGE,
    ITEM_TYPE_TEXT,
    ITEM_TYPE_VIDEO,
    ITEM_TYPE_VOICE,
    sanitize_filename,
)


def test_aes_ecb_roundtrip_and_padded_size() -> None:
    key = bytes.fromhex("00112233445566778899aabbccddeeff")
    for payload in [b"", b"a", b"0123456789abcdef", b"hello world" * 10]:
        ct = aes_ecb_encrypt(payload, key)
        assert len(ct) == aes_ecb_padded_size(len(payload))
        assert aes_ecb_decrypt(ct, key) == payload


def test_parse_cdn_aes_key_both_encodings() -> None:
    raw_key = bytes.fromhex("0f1e2d3c4b5a69788796a5b4c3d2e1f0")
    b64_raw = base64.b64encode(raw_key).decode("ascii")
    b64_hex = base64.b64encode(raw_key.hex().encode("ascii")).decode("ascii")

    assert parse_cdn_aes_key(b64_raw) == raw_key
    assert parse_cdn_aes_key(b64_hex) == raw_key

    with pytest.raises(ValueError):
        parse_cdn_aes_key(base64.b64encode(b"short").decode("ascii"))


def test_sanitize_filename_blocks_traversal() -> None:
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("..\\..\\secret\\report?.pdf") == "report_.pdf"
    assert sanitize_filename("...") == "attachment.bin"


def test_inbound_media_download_and_quote_voice(tmp_path: Path) -> None:
    img_key = bytes.fromhex("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    file_key = bytes.fromhex("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    video_key = bytes.fromhex("cccccccccccccccccccccccccccccccc")

    png_plain = b"\x89PNG\r\n\x1a\n" + b"PNGDATA"
    pdf_plain = b"%PDF-1.4 sample competitor deck"
    mp4_plain = b"\x00\x00\x00\x18ftypmp42"

    img_ct = aes_ecb_encrypt(png_plain, img_key)
    file_ct = aes_ecb_encrypt(pdf_plain, file_key)
    video_ct = aes_ecb_encrypt(mp4_plain, video_key)
    plain_jpg = b"\xff\xd8\xff\xe0PLAINJPEG"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "param_img" in url:
            return httpx.Response(200, content=img_ct)
        if "param_plain_img" in url:
            return httpx.Response(200, content=plain_jpg)
        if "param_file" in url:
            return httpx.Response(200, content=file_ct)
        if "param_video" in url:
            return httpx.Response(200, content=video_ct)
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = ILinkClient(
        base_url="https://ilink.example.test",
        cdn_base_url="https://cdn.example.test/c2c",
        token="tok-123",
        http_client=http,
    )

    msg = {
        "message_id": 9007199254740993123,
        "seq": 42,
        "from_user_id": "wx_user_1@im.wechat",
        "create_time_ms": 1760000000000,
        "context_token": "ctx-abc",
        "item_list": [
            {
                "type": ITEM_TYPE_TEXT,
                "text_item": {"text": "/strategy 分析调研报告"},
                "ref_msg": {
                    "title": "调研群摘要",
                    "message_item": {"type": ITEM_TYPE_TEXT, "text_item": {"text": "上一条报价单"}},
                },
            },
            {
                "type": ITEM_TYPE_IMAGE,
                "image_item": {
                    "aeskey": img_key.hex(),
                    "media": {"encrypt_query_param": "param_img"},
                },
            },
            {
                "type": ITEM_TYPE_IMAGE,
                "image_item": {
                    "media": {"full_url": "https://cdn.example.test/c2c/download?encrypted_query_param=param_plain_img"},
                },
            },
            {
                "type": ITEM_TYPE_FILE,
                "file_item": {
                    "file_name": "../../reports/2026-matrix.pdf",
                    "media": {
                        "encrypt_query_param": "param_file",
                        "aes_key": base64.b64encode(file_key.hex().encode("ascii")).decode("ascii"),
                    },
                },
            },
            {
                "type": ITEM_TYPE_VIDEO,
                "video_item": {
                    "media": {
                        "encrypt_query_param": "param_video",
                        "aes_key": base64.b64encode(video_key).decode("ascii"),
                    },
                },
            },
            {
                "type": ITEM_TYPE_VOICE,
                "voice_item": {"text": "重点看他们的定价策略"},
            },
        ],
    }

    inbox = tmp_path / "inbox"
    extracted = client.extract_inbound_message(msg, inbox_dir=inbox)

    assert extracted.msg_id == "9007199254740993123"
    assert extracted.context_token == "ctx-abc"
    assert extracted.voice_texts == ["重点看他们的定价策略"]
    assert extracted.quote_texts == ["调研群摘要 | 上一条报价单"]
    assert len(extracted.media_files) == 4

    img1, img2, doc, vid = extracted.media_files
    assert img1.path.read_bytes() == png_plain
    assert img1.path.suffix == ".png"
    assert img2.path.read_bytes() == plain_jpg
    assert img2.path.suffix == ".jpg"
    assert doc.path.read_bytes() == pdf_plain
    assert doc.path.name == "9007199254740993123_2026-matrix.pdf"
    assert vid.path.read_bytes() == mp4_plain
    assert vid.path.suffix == ".mp4"


def test_outbound_upload_and_send_file(tmp_path: Path) -> None:
    sample = tmp_path / "summary.png"
    plaintext = b"\x89PNG\r\n\x1a\n" + b"payload-12345"
    sample.write_bytes(plaintext)

    captured_upload_body: bytes | None = None
    captured_getupload: dict | None = None
    sent_messages: list[dict] = []
    cdn_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_upload_body, captured_getupload, cdn_attempts
        url = str(request.url)
        if url.endswith("/ilink/bot/getuploadurl"):
            captured_getupload = json.loads(request.content)
            return httpx.Response(
                200,
                json={"upload_param": "up_param_xyz"},
            )
        if "cdn.example.test/c2c/upload" in url:
            cdn_attempts += 1
            if cdn_attempts == 1:
                return httpx.Response(502, headers={"x-error-message": "transient"})
            captured_upload_body = request.content
            return httpx.Response(200, headers={"x-encrypted-param": "dl_param_999"})
        if url.endswith("/ilink/bot/sendmessage"):
            sent_messages.append(json.loads(request.content))
            return httpx.Response(200, json={"ret": 0})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = ILinkClient(
        base_url="https://ilink.example.test",
        cdn_base_url="https://cdn.example.test/c2c",
        token="tok-123",
        http_client=http,
    )
    resps = client.send_file("user_1", sample, context_token="ctx-1", caption="调研图")
    assert len(resps) == 2
    assert cdn_attempts == 2
    assert captured_getupload is not None
    assert captured_getupload["rawsize"] == len(plaintext)
    assert captured_getupload["rawfilemd5"] == hashlib.md5(plaintext).hexdigest()
    assert captured_getupload["filesize"] == aes_ecb_padded_size(len(plaintext))
    assert captured_getupload["no_need_thumb"] is True

    # Verify uploaded ciphertext decrypts back to plaintext using the hex key sent to getuploadurl
    key = bytes.fromhex(captured_getupload["aeskey"])
    assert captured_upload_body is not None
    assert aes_ecb_decrypt(captured_upload_body, key) == plaintext

    # First sendmessage is caption text, second is image_item
    assert sent_messages[0]["msg"]["item_list"][0]["text_item"]["text"] == "调研图"
    img_item = sent_messages[1]["msg"]["item_list"][0]
    assert img_item["type"] == ITEM_TYPE_IMAGE
    media_ref = img_item["image_item"]["media"]
    assert media_ref["encrypt_query_param"] == "dl_param_999"
    assert parse_cdn_aes_key(media_ref["aes_key"]) == key


def test_outbound_upload_4xx_aborts_immediately(tmp_path: Path) -> None:
    sample = tmp_path / "doc.txt"
    sample.write_bytes(b"hello")
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        url = str(request.url)
        if url.endswith("/ilink/bot/getuploadurl"):
            return httpx.Response(200, json={"upload_full_url": "https://cdn.example.test/direct-up"})
        if "direct-up" in url:
            attempts += 1
            return httpx.Response(403, headers={"x-error-message": "forbidden"})
        return httpx.Response(404)

    client = ILinkClient(
        base_url="https://ilink.example.test",
        token="tok-123",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(ILinkError, match="client error 403"):
        client.upload_file_to_cdn(sample, "u1")
    assert attempts == 1
