"""WeCom long-connection inbound media download and AES-256-CBC decryption."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import httpx

from .crypto import aes_256_cbc_decrypt, parse_wecom_aes_key
from .ilink_client import (
    ITEM_TYPE_FILE,
    ITEM_TYPE_IMAGE,
    ITEM_TYPE_VIDEO,
    InboundMediaFile,
    _unique_target,
    detect_image_extension,
    sanitize_filename,
)
from .wecom_protocol import WeComMediaDescriptor

logger = logging.getLogger(__name__)

DEFAULT_MEDIA_TIMEOUT_SEC = 60.0


class WeComMediaDownloader:
    """Downloads WeCom ``url`` + ``aeskey`` media into the shared inbox layout."""

    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        timeout_sec: float = DEFAULT_MEDIA_TIMEOUT_SEC,
    ) -> None:
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(follow_redirects=True)
        self._timeout = timeout_sec

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def save_media(
        self,
        descriptor: WeComMediaDescriptor,
        *,
        msg_id: str,
        inbox_dir: Path,
        date_str: str | None = None,
        index: int = 0,
    ) -> InboundMediaFile:
        if not descriptor.url:
            raise ValueError(f"{descriptor.kind} message missing download url")

        resp = self._client.get(descriptor.url, timeout=self._timeout)
        resp.raise_for_status()
        raw_bytes = resp.content
        if descriptor.aeskey:
            key = parse_wecom_aes_key(descriptor.aeskey)
            data = aes_256_cbc_decrypt(raw_bytes, key)
        else:
            # Long-connection callbacks always carry aeskey; keep a plain fallback
            # for mock/compatible servers that return unencrypted bytes.
            data = raw_bytes

        day_dir = Path(inbox_dir) / (date_str or datetime.now().strftime("%Y-%m-%d"))
        day_dir.mkdir(parents=True, exist_ok=True)
        safe_msg_id = sanitize_filename(msg_id, default_name="msg")
        suffix = f"_{index}" if index > 0 else ""

        if descriptor.kind == "image":
            ext = detect_image_extension(data)
            filename = f"image{suffix}{ext}"
            target = _unique_target(day_dir, f"{safe_msg_id}_{filename}")
            target.write_bytes(data)
            return InboundMediaFile(
                item_type=ITEM_TYPE_IMAGE,
                path=target,
                filename=filename,
                mime_hint="image/*",
            )

        if descriptor.kind == "video":
            filename = f"video{suffix}.mp4"
            target = _unique_target(day_dir, f"{safe_msg_id}_{filename}")
            target.write_bytes(data)
            return InboundMediaFile(
                item_type=ITEM_TYPE_VIDEO,
                path=target,
                filename=filename,
                mime_hint="video/mp4",
            )

        filename = sanitize_filename(
            descriptor.filename,
            default_name=f"file{suffix}.bin" if suffix else "file.bin",
        )
        target = _unique_target(day_dir, f"{safe_msg_id}_{filename}")
        target.write_bytes(data)
        return InboundMediaFile(
            item_type=ITEM_TYPE_FILE,
            path=target,
            filename=filename,
        )
