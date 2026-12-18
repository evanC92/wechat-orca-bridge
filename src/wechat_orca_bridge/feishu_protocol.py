"""Feishu (Lark) self-built app bot event parsing and outbound message helpers.

Event payloads follow the official ``im.message.receive_v1`` schema documented at
https://open.feishu.cn/document/server-docs/im-v1/message/events/receive and the
bot long-connection guide at
https://open.feishu.cn/document/client-docs/bot-v3/bot-overview .

Both raw v2 event dicts (as delivered by the long connection) and ``lark-oapi``
SDK event objects are accepted by :func:`parse_message_receive_event`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .ilink_client import ExtractedMessage, InboundMediaFile

logger = logging.getLogger(__name__)

EVENT_MESSAGE_RECEIVE = "im.message.receive_v1"

CHAT_TYPE_P2P = "p2p"
CHAT_TYPE_GROUP = "group"

_PLACEHOLDER_RE = re.compile(r"@_user_\d+")
_SPACE_RE = re.compile(r"[ \t]{2,}")


@dataclass
class FeishuMention:
    key: str = ""
    name: str = ""
    open_id: str = ""
    user_id: str = ""
    union_id: str = ""
    mentioned_type: str = ""


@dataclass
class FeishuMediaDescriptor:
    kind: str  # "image" | "file" | "audio" | "video"
    file_key: str
    resource_type: str = "file"  # official resource API ``type`` query value
    filename: str | None = None


@dataclass
class FeishuInboundMessage:
    bot_name: str
    event_id: str
    dedup_key: str
    msg_id: str
    event_type: str
    chat_id: str
    chat_type: str
    sender_type: str
    from_user_id: str
    sender_ids: list[str] = field(default_factory=list)
    thread_id: str = ""
    root_id: str = ""
    parent_id: str = ""
    message_type: str = ""
    text: str = ""
    raw_text: str = ""
    bot_mentioned: bool = False
    mention_fallback: bool = False
    mentions: list[FeishuMention] = field(default_factory=list)
    media_descriptors: list[FeishuMediaDescriptor] = field(default_factory=list)
    media_files: list[InboundMediaFile] = field(default_factory=list)
    media_errors: list[str] = field(default_factory=list)
    create_time_ms: int | None = None
    date_str: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    extracted: ExtractedMessage | None = None

    @property
    def combined_text(self) -> str:
        return self.text.strip()

    @property
    def chat_type_label(self) -> str:
        return "群聊" if self.chat_type == CHAT_TYPE_GROUP else "单聊"


class FeishuMediaSaver(Protocol):
    def save_media(
        self,
        descriptor: FeishuMediaDescriptor,
        *,
        msg_id: str,
        inbox_dir: Path,
        date_str: str | None = None,
        index: int = 0,
    ) -> InboundMediaFile: ...


def normalize_chat_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return CHAT_TYPE_P2P
    if "group" in text or text == "2":
        return CHAT_TYPE_GROUP
    if text in {"p2p", "single", "single_chat", "private", "direct", "1"}:
        return CHAT_TYPE_P2P
    return text


def parse_content_json(content: Any) -> dict[str, Any]:
    """Parse Feishu's JSON-string ``message.content`` into a dict."""
    if isinstance(content, dict):
        return content
    if not isinstance(content, str) or not content.strip():
        return {}
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_time_ms(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value < 10_000_000_000:
        return value * 1000
    return value


def resolve_message_id(message: dict[str, Any], header: dict[str, Any] | None = None) -> str:
    """Return ``message.message_id``; fall back to ``header.event_id`` or a stable digest."""
    msg_id = str(message.get("message_id") or "").strip()
    if msg_id:
        return msg_id
    if isinstance(header, dict):
        event_id = str(header.get("event_id") or "").strip()
        if event_id:
            return event_id
    return hashlib.sha256(
        json.dumps(message, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]


def _parse_mentions(raw_mentions: Any) -> list[FeishuMention]:
    mentions: list[FeishuMention] = []
    if not isinstance(raw_mentions, list):
        return mentions
    for item in raw_mentions:
        if not isinstance(item, dict):
            continue
        id_obj = item.get("id") if isinstance(item.get("id"), dict) else {}
        mentions.append(
            FeishuMention(
                key=str(item.get("key") or "").strip(),
                name=str(item.get("name") or "").strip(),
                open_id=str(id_obj.get("open_id") or item.get("open_id") or "").strip(),
                user_id=str(id_obj.get("user_id") or item.get("user_id") or "").strip(),
                union_id=str(id_obj.get("union_id") or item.get("union_id") or "").strip(),
                mentioned_type=str(item.get("mentioned_type") or "").strip(),
            )
        )
    return mentions


def _identify_bot_mentions(
    haystack: str,
    mentions: list[FeishuMention],
    mention_names: tuple[str, ...] | list[str] = (),
    bot_open_id: str | None = None,
) -> tuple[set[str], bool, bool]:
    """Determine which mention placeholder keys belong to this bot.

    Returns ``(bot_keys, bot_mentioned, fallback_used)``.

    Matching order:
    1. ``mention.id.open_id`` (or user_id/union_id) equals the configured/resolved
       bot open_id.
    2. ``mention.name`` (or placeholder key) matches one of ``mention_names``.
    3. Best-effort fallback when no bot open_id is known: Feishu only delivers
       group messages that @ the bot, so treat the leading/first mention as the
       bot placeholder (``@_user_1``).
    """
    names = {n.strip().lstrip("@").lower() for n in mention_names if n and str(n).strip()}
    bot_id = (bot_open_id or "").strip()
    matched: set[str] = set()
    for mention in mentions:
        if not mention.key:
            continue
        if bot_id and bot_id in {mention.open_id, mention.user_id, mention.union_id}:
            matched.add(mention.key)
            continue
        name = mention.name.strip().lstrip("@").lower()
        key = mention.key.strip().lower()
        if (name and name in names) or (key and key in names):
            matched.add(mention.key)

    fallback_used = False
    if not matched and mentions and not bot_id:
        stripped_hay = (haystack or "").lstrip()
        chosen: FeishuMention | None = None
        for mention in mentions:
            if mention.key and stripped_hay.startswith(mention.key):
                chosen = mention
                break
        if chosen is None:
            for mention in mentions:
                if mention.key and mention.key in (haystack or ""):
                    chosen = mention
                    break
        if chosen is None:
            chosen = mentions[0]
        if chosen.key:
            matched.add(chosen.key)
            fallback_used = True
    return matched, bool(matched), fallback_used


def strip_feishu_mentions(
    text: str,
    mentions: tuple[FeishuMention, ...] | list[FeishuMention] = (),
    *,
    bot_mention_keys: tuple[str, ...] | list[str] | set[str] = (),
    mention_names: tuple[str, ...] | list[str] = (),
    bot_open_id: str | None = None,
) -> str:
    """Remove the bot's ``@_user_1`` placeholder and render other mentions as ``@name``.

    Residual ``@_user_N`` placeholder tokens are always removed so the LLM never
    sees Feishu's opaque mention placeholders.
    """
    raw = text or ""
    if not raw:
        return ""
    keys = set(bot_mention_keys)
    if not keys and mentions:
        keys, _mentioned, _fallback = _identify_bot_mentions(
            raw, list(mentions), mention_names=mention_names, bot_open_id=bot_open_id
        )
    mention_list = list(mentions or [])
    for mention in sorted(mention_list, key=lambda m: len(m.key or ""), reverse=True):
        if not mention.key:
            continue
        replacement = "" if mention.key in keys else (f"@{mention.name}" if mention.name else "")
        pattern = re.compile(re.escape(mention.key) + r"(?![A-Za-z0-9_])")
        raw = pattern.sub(replacement, raw)
    raw = _PLACEHOLDER_RE.sub("", raw)
    raw = _SPACE_RE.sub(" ", raw)
    return raw.strip()


def _parse_post_content(
    content_obj: dict[str, Any],
    mentions: list[FeishuMention],
    bot_keys: set[str],
) -> tuple[str, list[FeishuMediaDescriptor]]:
    body: Any = content_obj
    if isinstance(body, dict) and "content" not in body:
        for locale in ("zh_cn", "en_us", "ja_jp"):
            candidate = body.get(locale)
            if isinstance(candidate, dict) and "content" in candidate:
                body = candidate
                break
        else:
            for candidate in body.values():
                if isinstance(candidate, dict) and "content" in candidate:
                    body = candidate
                    break

    descriptors: list[FeishuMediaDescriptor] = []
    lines: list[str] = []
    if not isinstance(body, dict):
        return "", descriptors

    lookup: dict[str, FeishuMention] = {}
    for mention in mentions:
        for ident in (mention.key, mention.open_id, mention.user_id, mention.union_id):
            if ident:
                lookup.setdefault(ident, mention)

    title = str(body.get("title") or "").strip()
    if title:
        lines.append(title)

    paragraphs = body.get("content")
    if not isinstance(paragraphs, list):
        return "\n".join(lines), descriptors
    for para in paragraphs:
        if isinstance(para, str):
            if para.strip():
                lines.append(para.strip())
            continue
        if not isinstance(para, list):
            continue
        parts: list[str] = []
        for tag in para:
            if not isinstance(tag, dict):
                continue
            tag_type = str(tag.get("tag") or "").strip().lower()
            if tag_type == "text":
                parts.append(str(tag.get("text") or ""))
            elif tag_type == "at":
                uid = str(tag.get("user_id") or "").strip()
                mention = lookup.get(uid)
                if mention is not None:
                    if mention.key in bot_keys:
                        continue
                    if mention.name:
                        parts.append(f"@{mention.name}")
                elif uid in bot_keys:
                    continue
                elif uid.startswith("@_user_"):
                    parts.append(uid)
                elif uid:
                    parts.append(f"@{uid}")
            elif tag_type == "img":
                parts.append("[图片]")
                image_key = str(tag.get("image_key") or "").strip()
                if image_key:
                    descriptors.append(
                        FeishuMediaDescriptor(
                            kind="image", file_key=image_key, resource_type="image"
                        )
                    )
            elif tag_type == "media":
                parts.append("[视频]")
            elif tag_type == "emotion":
                parts.append("[表情]")
            elif tag_type == "a":
                label = str(tag.get("text") or "").strip()
                href = str(tag.get("href") or "").strip()
                parts.append(label or href)
            elif tag_type in ("code_block", "code"):
                parts.append(str(tag.get("text") or ""))
            elif tag_type == "hr":
                parts.append("---")
            else:
                txt = tag.get("text")
                if txt:
                    parts.append(str(txt))
        line = "".join(parts).strip()
        if line:
            lines.append(line)
    return "\n".join(lines), descriptors


def _parse_message_content(
    message_type: str,
    content_obj: dict[str, Any],
    mentions: list[FeishuMention],
    bot_keys: set[str],
) -> tuple[str, list[FeishuMediaDescriptor]]:
    msg_type = (message_type or "").strip().lower()
    descriptors: list[FeishuMediaDescriptor] = []

    if msg_type == "text":
        return str(content_obj.get("text") or ""), descriptors

    if msg_type == "post":
        return _parse_post_content(content_obj, mentions, bot_keys)

    if msg_type == "image":
        image_key = str(content_obj.get("image_key") or "").strip()
        if image_key:
            descriptors.append(
                FeishuMediaDescriptor(kind="image", file_key=image_key, resource_type="image")
            )
        return "", descriptors

    if msg_type == "file":
        file_key = str(content_obj.get("file_key") or "").strip()
        filename = str(content_obj.get("file_name") or "").strip() or None
        if file_key:
            descriptors.append(
                FeishuMediaDescriptor(
                    kind="file", file_key=file_key, resource_type="file", filename=filename
                )
            )
        return "", descriptors

    if msg_type == "audio":
        file_key = str(content_obj.get("file_key") or "").strip()
        if file_key:
            descriptors.append(
                FeishuMediaDescriptor(
                    kind="audio",
                    file_key=file_key,
                    resource_type="file",
                    filename=str(content_obj.get("file_name") or "").strip() or None,
                )
            )
        return "", descriptors

    if msg_type == "media":
        file_key = str(content_obj.get("file_key") or "").strip()
        filename = str(content_obj.get("file_name") or "").strip() or None
        if file_key:
            descriptors.append(
                FeishuMediaDescriptor(
                    kind="video", file_key=file_key, resource_type="file", filename=filename
                )
            )
        return "", descriptors

    if msg_type == "sticker":
        file_key = str(content_obj.get("file_key") or "").strip()
        if file_key:
            descriptors.append(
                FeishuMediaDescriptor(
                    kind="image", file_key=file_key, resource_type="image", filename="sticker.png"
                )
            )
        return "", descriptors

    # Best effort for share/other payloads that carry simple text fields.
    for key in ("text", "title"):
        val = content_obj.get(key)
        if isinstance(val, str) and val.strip():
            return val, descriptors
    return "", descriptors


def _build_extracted(inbound: FeishuInboundMessage) -> ExtractedMessage:
    return ExtractedMessage(
        dedup_key=inbound.dedup_key,
        msg_id=inbound.msg_id,
        seq=None,
        from_user_id=inbound.from_user_id,
        to_user_id=inbound.chat_id,
        context_token=None,
        create_time_ms=inbound.create_time_ms,
        text=inbound.text,
        media_files=list(inbound.media_files),
        raw=inbound.raw,
    )


def _coerce_event_dict(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    if hasattr(payload, "event"):
        try:
            import lark_oapi as lark  # lazy import for SDK event objects

            marshaled = lark.JSON.marshal(payload)
            if isinstance(marshaled, str):
                marshaled = json.loads(marshaled)
            if isinstance(marshaled, dict):
                return marshaled
        except Exception:
            logger.debug("Failed to marshal lark-oapi event object", exc_info=True)
    raise ValueError("Feishu event payload must be a dict or a lark-oapi event object")


def parse_message_receive_event(
    payload: Any,
    *,
    bot_name: str,
    mention_names: tuple[str, ...] | list[str] = (),
    bot_open_id: str | None = None,
    inbox_dir: Path | None = None,
    download_media: bool = False,
    media_saver: FeishuMediaSaver | None = None,
    now: datetime | None = None,
) -> FeishuInboundMessage:
    """Parse one ``im.message.receive_v1`` event into a normalized inbound message."""
    data = _coerce_event_dict(payload)
    header = data.get("header") if isinstance(data.get("header"), dict) else {}
    event = data.get("event") if isinstance(data.get("event"), dict) else {}
    if not event:
        raise ValueError("Feishu message event missing 'event' object")

    event_type = str(header.get("event_type") or data.get("type") or EVENT_MESSAGE_RECEIVE).strip()
    if event_type and event_type != EVENT_MESSAGE_RECEIVE:
        raise ValueError(f"Unsupported Feishu event_type: {event_type}")

    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    if not message:
        raise ValueError("Feishu message event missing 'event.message' object")

    event_id = str(header.get("event_id") or "").strip()
    msg_id = resolve_message_id(message, header)
    dedup_key = f"feishu:{bot_name}:{msg_id}"

    sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
    sender_id = sender.get("sender_id") if isinstance(sender.get("sender_id"), dict) else {}
    open_id = str(sender_id.get("open_id") or "").strip()
    user_id = str(sender_id.get("user_id") or "").strip()
    union_id = str(sender_id.get("union_id") or "").strip()
    sender_ids: list[str] = []
    for ident in (open_id, user_id, union_id):
        if ident and ident not in sender_ids:
            sender_ids.append(ident)
    from_user_id = open_id or user_id or union_id
    sender_type = str(sender.get("sender_type") or "").strip()

    chat_id = str(message.get("chat_id") or "").strip()
    chat_type = normalize_chat_type(message.get("chat_type") or "")
    thread_id = str(message.get("thread_id") or "").strip()
    root_id = str(message.get("root_id") or "").strip()
    parent_id = str(message.get("parent_id") or "").strip()
    message_type = str(message.get("message_type") or "").strip().lower()
    content_raw = message.get("content")
    content_obj = parse_content_json(content_raw)
    haystack = (
        content_raw
        if isinstance(content_raw, str)
        else json.dumps(content_obj, ensure_ascii=False)
    )

    mentions = _parse_mentions(message.get("mentions"))
    bot_keys, bot_mentioned, fallback_used = _identify_bot_mentions(
        haystack, mentions, mention_names=mention_names, bot_open_id=bot_open_id
    )
    raw_text, descriptors = _parse_message_content(message_type, content_obj, mentions, bot_keys)
    cleaned_text = strip_feishu_mentions(
        raw_text,
        mentions,
        bot_mention_keys=bot_keys,
        mention_names=mention_names,
        bot_open_id=bot_open_id,
    )

    create_time_ms = _parse_time_ms(message.get("create_time") or header.get("create_time"))
    if create_time_ms:
        date_str = datetime.fromtimestamp(create_time_ms / 1000.0).strftime("%Y-%m-%d")
    elif now is not None:
        date_str = now.strftime("%Y-%m-%d")
    else:
        date_str = datetime.now().strftime("%Y-%m-%d")

    inbound = FeishuInboundMessage(
        bot_name=bot_name,
        event_id=event_id,
        dedup_key=dedup_key,
        msg_id=msg_id,
        event_type=event_type,
        chat_id=chat_id,
        chat_type=chat_type,
        sender_type=sender_type,
        from_user_id=from_user_id,
        sender_ids=sender_ids,
        thread_id=thread_id,
        root_id=root_id,
        parent_id=parent_id,
        message_type=message_type,
        text=cleaned_text,
        raw_text=raw_text,
        bot_mentioned=bot_mentioned,
        mention_fallback=fallback_used,
        mentions=mentions,
        media_descriptors=descriptors,
        create_time_ms=create_time_ms,
        date_str=date_str,
        raw=data,
    )
    inbound.extracted = _build_extracted(inbound)
    if download_media and media_saver is not None and inbox_dir is not None:
        download_feishu_inbound_media(
            inbound, inbox_dir=inbox_dir, media_saver=media_saver, date_str=date_str
        )
    return inbound


def download_feishu_inbound_media(
    inbound: FeishuInboundMessage,
    *,
    inbox_dir: Path,
    media_saver: FeishuMediaSaver,
    date_str: str | None = None,
) -> FeishuInboundMessage:
    """Download all media descriptors via the message resource API and attach results."""
    day = date_str or inbound.date_str
    for idx, desc in enumerate(inbound.media_descriptors):
        try:
            saved = media_saver.save_media(
                desc,
                msg_id=inbound.msg_id,
                inbox_dir=inbox_dir,
                date_str=day,
                index=idx,
            )
            if saved is not None:
                inbound.media_files.append(saved)
        except Exception as exc:
            logger.warning(
                "Feishu inbound media download failed (bot=%s msg=%s kind=%s): %s",
                inbound.bot_name,
                inbound.msg_id,
                desc.kind,
                exc,
            )
            inbound.media_errors.append(f"{desc.kind}: {exc}")
    inbound.extracted = _build_extracted(inbound)
    return inbound


# ---------------------------------------------------------------------------
# Outbound helpers
# ---------------------------------------------------------------------------

_RECEIVE_ID_TYPE_ALIASES: dict[str, str] = {
    "open_id": "open_id",
    "openid": "open_id",
    "p2p": "open_id",
    "single": "open_id",
    "single_chat": "open_id",
    "private": "open_id",
    "user": "open_id",
    "direct": "open_id",
    "chat_id": "chat_id",
    "chatid": "chat_id",
    "group": "chat_id",
    "group_chat": "chat_id",
    "chat": "chat_id",
    "user_id": "user_id",
    "userid": "user_id",
    "union_id": "union_id",
    "unionid": "union_id",
    "email": "email",
}


def resolve_receive_id_type(chat_type: Any = None, to: str = "") -> str:
    """Map a friendly ``chat_type`` to the official ``receive_id_type`` value.

    ``p2p``/``open_id`` -> ``open_id``; ``group``/``chat_id`` -> ``chat_id``.
    When omitted, ``oc_``-prefixed targets are treated as chat_id, else open_id.
    """
    if isinstance(chat_type, bool):
        raise ValueError(f"Invalid chat_type for Feishu: {chat_type!r}")
    raw = str(chat_type or "").strip().lower()
    if not raw:
        return "chat_id" if str(to or "").strip().startswith("oc_") else "open_id"
    resolved = _RECEIVE_ID_TYPE_ALIASES.get(raw)
    if resolved is None:
        raise ValueError(
            f"Invalid chat_type for Feishu: {chat_type!r} "
            "(expected p2p/open_id or group/chat_id)"
        )
    return resolved


def build_text_content(text: str) -> str:
    """Build the JSON string required for ``msg_type='text'`` message content."""
    return json.dumps({"text": text or ""}, ensure_ascii=False)


@dataclass(frozen=True)
class FeishuReplyTarget:
    """Resolved target for ``POST /im/v1/messages/:message_id/reply``."""

    message_id: str
    reply_in_thread: bool


def resolve_reply_target(
    inbound: FeishuInboundMessage,
    *,
    thread_root_id: str | None = None,
) -> FeishuReplyTarget:
    """Choose the reply endpoint's path ``message_id`` and ``reply_in_thread``.

    Official docs: ``POST /open-apis/im/v1/messages/:message_id/reply`` takes
    the message being replied to; ``reply_in_thread=true`` makes a threaded
    reply, and a target that is already part of a thread defaults to a
    threaded reply. For group messages we reply to the trigger message (or
    the existing thread's root) with ``reply_in_thread=true`` so the ACK and
    final reply land in the same thread instead of creating top-level group
    messages. When an event only carries ``thread_id``, ``thread_root_id`` is
    the root message resolved through the thread-history API.
    """
    trigger_id = (inbound.msg_id or "").strip()
    root_id = (inbound.root_id or "").strip()
    parent_id = (inbound.parent_id or "").strip()
    thread_id = (inbound.thread_id or "").strip()
    resolved_root = (thread_root_id or "").strip()

    if inbound.chat_type == CHAT_TYPE_GROUP:
        if thread_id or root_id or parent_id:
            target = root_id or parent_id or resolved_root or trigger_id
            return FeishuReplyTarget(message_id=target, reply_in_thread=True)
        return FeishuReplyTarget(message_id=trigger_id, reply_in_thread=True)

    # p2p / direct chats keep normal message replies (no forced thread).
    return FeishuReplyTarget(message_id=trigger_id, reply_in_thread=False)


def build_post_content(text: str, *, title: str = "") -> str:
    """Build a localized rich-text ``post`` content JSON string (zh_cn)."""
    lines = (text or "").splitlines() or [""]
    paragraphs = [[{"tag": "text", "text": line}] for line in lines]
    payload = {"zh_cn": {"title": title or "", "content": paragraphs}}
    return json.dumps(payload, ensure_ascii=False)
