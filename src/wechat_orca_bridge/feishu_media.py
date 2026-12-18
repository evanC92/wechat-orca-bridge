"""Feishu inbound message resource download into the shared inbox layout."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from .feishu_client import FeishuApiClient
from .feishu_protocol import FeishuMediaDescriptor
from .ilink_client import (
    ITEM_TYPE_FILE,
    ITEM_TYPE_IMAGE,
    ITEM_TYPE_VIDEO,
    ITEM_TYPE_VOICE,
    InboundMediaFile,
    _unique_target,
    detect_image_extension,
    sanitize_filename,
)

logger = logging.getLogger(__name__)

_EXT_BY_CONTENT_TYPE = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "audio/opus": ".opus",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}


def _base_content_type(content_type: str) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def _ext_from_filename(name: str | None) -> str:
    if not name:
        return ""
    suffix = Path(name).suffix
    if suffix and len(suffix) <= 12 and suffix[1:].isalnum():
        return suffix.lower()
    return ""


class FeishuMediaDownloader:
    """Downloads Feishu message resources via ``im/v1/messages/.../resources/...``."""

    def __init__(self, api_client: FeishuApiClient) -> None:
        self.api = api_client

    def save_media(
        self,
        descriptor: FeishuMediaDescriptor,
        *,
        msg_id: str,
        inbox_dir: Path,
        date_str: str | None = None,
        index: int = 0,
    ) -> InboundMediaFile:
        if not descriptor.file_key:
            raise ValueError(f"{descriptor.kind} message missing file_key")
        data, content_type = self.api.download_message_resource(
            message_id=msg_id,
            file_key=descriptor.file_key,
            resource_type=descriptor.resource_type,
        )
        if not data:
            raise ValueError("empty resource body returned by Feishu")

        day_dir = Path(inbox_dir) / (date_str or datetime.now().strftime("%Y-%m-%d"))
        day_dir.mkdir(parents=True, exist_ok=True)
        safe_msg_id = sanitize_filename(msg_id, default_name="msg")
        suffix = f"_{index}" if index > 0 else ""
        kind = (descriptor.kind or "file").strip().lower()
        base_ct = _base_content_type(content_type)

        if kind == "image":
            ext = detect_image_extension(data)
            if ext == ".bin":
                ext = _EXT_BY_CONTENT_TYPE.get(base_ct, ".bin")
            filename = f"image{suffix}{ext}"
            item_type = ITEM_TYPE_IMAGE
            mime_hint = content_type or "image/*"
        elif kind == "audio":
            ext = _ext_from_filename(descriptor.filename) or _EXT_BY_CONTENT_TYPE.get(base_ct, ".opus")
            filename = sanitize_filename(
                descriptor.filename, default_name=f"audio{suffix}{ext}"
            )
            item_type = ITEM_TYPE_VOICE
            mime_hint = content_type or "audio/opus"
        elif kind == "video":
            ext = _ext_from_filename(descriptor.filename) or _EXT_BY_CONTENT_TYPE.get(base_ct, ".mp4")
            filename = sanitize_filename(
                descriptor.filename, default_name=f"video{suffix}{ext}"
            )
            item_type = ITEM_TYPE_VIDEO
            mime_hint = content_type or "video/mp4"
        else:
            filename = sanitize_filename(
                descriptor.filename,
                default_name=f"file{suffix}.bin" if suffix else "file.bin",
            )
            item_type = ITEM_TYPE_FILE
            mime_hint = content_type or ""

        target = _unique_target(day_dir, f"{safe_msg_id}_{filename}")
        target.write_bytes(data)
        return InboundMediaFile(
            item_type=item_type,
            path=target,
            filename=filename,
            mime_hint=mime_hint,
        )
