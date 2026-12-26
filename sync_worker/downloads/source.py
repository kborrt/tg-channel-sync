from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from sync_worker.downloads.files import sanitize_name


PUBLIC_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?t\.me/([^/?#\s]+)(?:[/?#][^\s]*)?$",
    re.IGNORECASE,
)
MEDIA_TYPE_ORDER = (
    "photo",
    "video",
    "audio",
    "document",
    "animation",
    "voice",
    "sticker",
)
MEDIA_TYPES = set(MEDIA_TYPE_ORDER)
PAGE_SIZE = 100
MAX_LIVE_PAGES_PER_TICK = 50


def _clean_reference(source: str) -> str:
    value = str(source or "").strip()
    link = PUBLIC_LINK_RE.fullmatch(value)
    if link:
        value = link.group(1)
    return value.lstrip("@")


def _chat_type_name(chat: Any) -> str:
    chat_type = getattr(chat, "type", None)
    return str(getattr(chat_type, "value", chat_type) or "")


def _chat_reference(reference: str) -> int | str:
    if reference.lstrip("-").isdigit():
        return int(reference)
    return f"@{reference}"


async def _latest_message_id(client: Any, chat_id: int) -> int:
    async for message in client.get_chat_history(chat_id, limit=1):
        return int(getattr(message, "id", 0) or 0)
    return 0


async def resolve_source(client: Any, source: str) -> dict[str, Any]:
    reference = _clean_reference(source)
    if not reference:
        raise ValueError("请填写频道 ID、@用户名或公开频道链接")
    try:
        chat = await client.get_chat(_chat_reference(reference))
    except Exception as exc:
        raise ValueError(f"无法访问频道 {source}: {exc}") from exc

    if chat is None or _chat_type_name(chat) not in {"channel", "supergroup"}:
        raise ValueError("本地下载只支持频道或超级群")
    chat_id = int(getattr(chat, "id", 0) or 0)
    if chat_id >= 0:
        raise ValueError("本地下载只支持频道或超级群")

    latest_id = await _latest_message_id(client, chat_id)
    username = str(getattr(chat, "username", "") or "").strip().lstrip("@")
    title = str(getattr(chat, "title", "") or username or chat_id)
    return {"chat_id": chat_id, "title": title, "username": username, "latest_id": latest_id}


def _message_date(message: Any) -> datetime:
    value = getattr(message, "date", None) or getattr(message, "edit_date", None)
    if not isinstance(value, datetime):
        return datetime.now().astimezone()
    return value.astimezone() if value.tzinfo else value.replace(tzinfo=timezone.utc).astimezone()


def _extension(file_name: str, media_type: str) -> str:
    match = re.search(r"\.([A-Za-z0-9]+)$", file_name)
    if match:
        return match.group(1).lower()
    defaults = {"photo": "jpg", "voice": "oga", "sticker": "webp", "animation": "mp4"}
    return defaults.get(media_type, "")


def _message_link(chat_id: int, username: str, message_id: int) -> str:
    if username:
        return f"https://t.me/{username}/{message_id}"
    internal_id = str(abs(chat_id)).removeprefix("100")
    return f"https://t.me/c/{internal_id}/{message_id}"


def _message_body(message: Any) -> str:
    value = getattr(message, "caption", None) or getattr(message, "text", None)
    if value is None:
        return ""
    return str(getattr(value, "text", value) or "").strip()


def _caption_text(subscription: dict[str, Any], message: Any, message_id: int) -> str:
    if not subscription.get("save_caption", True):
        return ""
    body = _message_body(message)
    if not body:
        return ""
    username = str(subscription.get("username") or "")
    chat_id = int(subscription["chat_id"])
    published_at = _message_date(message)
    return "\n".join([
        f"频道: {subscription.get('title') or subscription.get('folder')}",
        f"发布时间: {published_at.isoformat(timespec='seconds')}",
        f"消息 ID: {message_id}",
        f"消息链接: {_message_link(chat_id, username, message_id)}",
        "",
        body,
    ])


def _size_allowed(media: Any, subscription: dict[str, Any]) -> bool:
    size = int(getattr(media, "file_size", 0) or 0)
    minimum = int(subscription.get("min_bytes") or 0)
    maximum = int(subscription.get("max_bytes") or 0)
    return (not minimum or size >= minimum) and (not maximum or size <= maximum)


def _extension_allowed(extension: str, include: set[str], exclude: set[str]) -> bool:
    if include and extension not in include:
        return False
    return not extension or extension not in exclude


def _make_tasks(subscription: dict[str, Any], message: Any) -> list[dict[str, Any]]:
    message_id = int(getattr(message, "id", 0) or 0)
    allowed_types = set(subscription.get("media_types") or [])
    include = {str(value).lower().lstrip(".") for value in subscription.get("include_extensions") or []}
    exclude = {str(value).lower().lstrip(".") for value in subscription.get("exclude_extensions") or []}
    published_at = _message_date(message)
    relative_folder = f"{subscription['folder']}/{published_at.strftime('%Y-%m')}"
    tasks = []
    for media_index, media_type in enumerate(MEDIA_TYPE_ORDER):
        media = getattr(message, media_type, None)
        if media is None or media_type not in allowed_types or not _size_allowed(media, subscription):
            continue
        original_name = str(getattr(media, "file_name", "") or "").strip() or f"{media_type}_{message_id}"
        extension = _extension(original_name, media_type)
        if not _extension_allowed(extension, include, exclude):
            continue
        stem_source = original_name[:-len(extension) - 1] if original_name.endswith(f".{extension}") else original_name
        stem = sanitize_name(stem_source, f"{message_id}_{media_type}")
        media_suffix = f"_{media_index + 1}" if media_index else ""
        file_name = f"{message_id}_{stem}{media_suffix}"
        if extension:
            file_name = f"{file_name}.{extension}"
        size_bytes = int(getattr(media, "file_size", 0) or 0)
        tasks.append({
            "message_id": message_id,
            "media_index": media_index,
            "media_type": media_type,
            "file_unique_id": str(getattr(media, "file_unique_id", "") or ""),
            "size_bytes": size_bytes,
            "file_name": file_name,
            "file_path": f"{relative_folder}/{file_name}",
            "caption_text": _caption_text(subscription, message, message_id),
            "status": "pending" if size_bytes > 0 else "failed",
            "error": "" if size_bytes > 0 else "媒体缺少有效文件大小",
        })
    return tasks


async def _load_page(client: Any, chat_id: int, offset_id: int) -> list[Any]:
    messages = [item async for item in client.get_chat_history(chat_id, offset_id=offset_id, limit=PAGE_SIZE)]
    messages.sort(key=lambda item: int(getattr(item, "id", 0) or 0), reverse=True)
    return messages


async def _history_messages(
    client: Any, subscription: dict[str, Any]
) -> tuple[list[Any], dict[str, int]]:
    chat_id = int(subscription["chat_id"])
    history_kind = str(subscription.get("history") or "recent")
    cursor = int(subscription.get("history_cursor") or 0)

    if history_kind == "recent":
        messages = await _load_page(client, chat_id, 0)
        return list(reversed(messages)), {"history_cursor": 0, "history_done": 1}

    lower_bound = max(1, int(subscription.get("start_id") or 1)) if history_kind == "range" else 1
    upper_bound = int(subscription.get("end_id") or 0)
    if history_kind == "range" and upper_bound <= 0:
        upper_bound = await _latest_message_id(client, chat_id)
    if history_kind == "range" and cursor <= 0:
        cursor = upper_bound + 1
    if upper_bound and cursor > upper_bound + 1:
        cursor = upper_bound + 1
    if upper_bound and upper_bound < lower_bound:
        return [], {"history_cursor": 0, "history_done": 1}

    page = await _load_page(client, chat_id, cursor)
    in_range = [
        item for item in page
        if lower_bound <= int(item.id) and (not upper_bound or int(item.id) <= upper_bound)
    ]
    if not page:
        return [], {"history_cursor": 0, "history_done": 1}
    lowest_id = min(int(item.id) for item in page)
    done = len(page) < PAGE_SIZE or lowest_id <= lower_bound
    return list(reversed(in_range)), {"history_cursor": lowest_id, "history_done": int(done)}


async def _live_messages(
    client: Any, subscription: dict[str, Any]
) -> tuple[list[Any], dict[str, int]]:
    chat_id = int(subscription["chat_id"])
    live_cursor = int(subscription.get("live_cursor") or 0)
    upper_id = await _latest_message_id(client, chat_id)
    if upper_id <= live_cursor:
        return [], {"live_cursor": max(live_cursor, upper_id)}

    collected = []
    page_cursor = upper_id + 1
    for _ in range(MAX_LIVE_PAGES_PER_TICK):
        page = await _load_page(client, chat_id, page_cursor)
        if not page:
            break
        collected.extend(item for item in page if live_cursor < int(item.id) <= upper_id)
        lowest_id = min(int(item.id) for item in page)
        if len(page) < PAGE_SIZE or lowest_id <= live_cursor:
            break
        page_cursor = lowest_id
    collected.sort(key=lambda item: int(item.id))
    return collected, {"live_cursor": upper_id}


async def scan_page(
    client: Any, subscription: dict[str, Any], *, live: bool
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    messages, cursors = await (
        _live_messages(client, subscription) if live else _history_messages(client, subscription)
    )
    tasks = []
    for message in messages:
        if getattr(message, "empty", False) or getattr(message, "service", False):
            continue
        tasks.extend(_make_tasks(subscription, message))
    return tasks, cursors
