from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any

from services.sync_services import normalize_channel_username
from sync_worker.downloads.files import sanitize_name
from storage.downloads import task_group_key


PUBLIC_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?t\.me/([^/?#\s]+)(?:[/?#][^\s]*)?$",
    re.IGNORECASE,
)
SOURCE_TYPES = ("channel", "saved", "private")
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


def _source_type(value: Any) -> str:
    kind = str(value or "channel").strip().lower()
    return kind if kind in SOURCE_TYPES else "channel"


def subscription_source_type(subscription: dict[str, Any]) -> str:
    options = subscription.get("options")
    raw = subscription.get("source_type")
    if raw is None and isinstance(options, dict):
        raw = options.get("source_type")
    return _source_type(raw)


async def _latest_message_id(client: Any, chat_id: int) -> int:
    async for message in client.get_chat_history(chat_id, limit=1):
        return int(getattr(message, "id", 0) or 0)
    return 0


async def resolve_source(client: Any, source: str, source_type: str = "channel") -> dict[str, Any]:
    kind = _source_type(source_type)
    owner = int(getattr(getattr(client, "me", None), "id", 0) or 0)
    if kind == "saved":
        if owner <= 0:
            raise ValueError("请先登录 Telegram 个人账号")
        latest_id = await _latest_message_id(client, owner)
        return {
            "chat_id": owner,
            "title": "收藏夹",
            "username": "",
            "source_type": kind,
            "latest_id": latest_id,
        }
    if kind == "private":
        if owner <= 0:
            raise ValueError("请先登录 Telegram 个人账号")
        raw_value = str(source or "").strip()
        reference = _clean_reference(raw_value)
        if reference.isdigit():
            peer: int | str = int(reference)
        else:
            username = normalize_channel_username(raw_value) or (
                reference if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", reference or "") else ""
            )
            if not username:
                raise ValueError("请填写私聊对象的用户 ID、@用户名或 t.me 链接")
            peer = f"@{username}"
        try:
            chat = await client.get_chat(peer)
        except Exception as exc:
            raise ValueError(f"无法访问私聊 {source}: {exc}") from exc
        chat_id = int(getattr(chat, "id", 0) or 0)
        if (
            chat is None
            or chat_id <= 0
            or _chat_type_name(chat) not in {"", "private", "bot"}
        ):
            raise ValueError("请选择个人或机器人私聊；频道或群组请选择对应来源类型")
        if chat_id == owner:
            raise ValueError("自己的账号请直接选择收藏夹")
        username = str(getattr(chat, "username", "") or "").strip().lstrip("@")
        title = str(
            getattr(chat, "first_name", None)
            or getattr(chat, "title", None)
            or username
            or chat_id
        )
        latest_id = await _latest_message_id(client, chat_id)
        return {
            "chat_id": chat_id,
            "title": title,
            "username": username,
            "source_type": kind,
            "latest_id": latest_id,
        }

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
    return {
        "chat_id": chat_id,
        "title": title,
        "username": username,
        "source_type": kind,
        "latest_id": latest_id,
    }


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


def _message_link(chat_id: int, username: str, message_id: int, source_type: str = "channel") -> str:
    if source_type == "channel":
        if username:
            return f"https://t.me/{username}/{message_id}"
        internal_id = str(abs(chat_id)).removeprefix("100")
        return f"https://t.me/c/{internal_id}/{message_id}"
    if source_type == "saved":
        return f"https://t.me/c/{chat_id}/{message_id}"
    if username:
        return f"https://t.me/{username}/{message_id}"
    return f"tg://openmessage?user_id={chat_id}&message_id={message_id}"


def _message_body(message: Any) -> str:
    value = getattr(message, "caption", None) or getattr(message, "text", None)
    if value is None:
        return ""
    return str(getattr(value, "text", value) or "").strip()


def message_folder(message: Any, message_id: int) -> str:
    body = _message_body(message)
    tags = list(dict.fromkeys(re.findall(r"(?<!\w)#[\w]+", body)))
    description = re.sub(r"(?<!\w)#[\w]+", "", body)
    first_line = next((line.strip() for line in description.splitlines() if line.strip()), "")
    return sanitize_name(" ".join([*tags, first_line]), f"消息_{message_id}")


def folder_from_body(body: str, fallback_message_id: int) -> str:
    tags = list(dict.fromkeys(re.findall(r"(?<!\w)#[\w]+", body or "")))
    description = re.sub(r"(?<!\w)#[\w]+", "", body or "")
    first_line = next((line.strip() for line in description.splitlines() if line.strip()), "")
    return sanitize_name(" ".join([*tags, first_line]), f"消息_{fallback_message_id}")


def _group_info_from_messages(group_messages: list[Any], fallback_id: int) -> dict[str, Any]:
    ordered = sorted(group_messages, key=lambda item: int(getattr(item, "id", 0) or 0))
    first = ordered[0] if ordered else None
    first_id = int(getattr(first, "id", 0) or fallback_id)
    body = next((_message_body(item) for item in ordered if _message_body(item)), "")
    published = _message_date(first).timestamp() if first is not None else time.time()
    return {
        "group_key": "",
        "folder": folder_from_body(body, first_id),
        "group_published_at": published,
        "body": body,
    }


def _caption_text(subscription: dict[str, Any], message: Any, message_id: int) -> str:
    if not subscription.get("save_caption", True):
        return ""
    body = _message_body(message)
    if not body:
        return ""
    source_type = subscription_source_type(subscription)
    username = str(subscription.get("username") or "")
    chat_id = int(subscription["chat_id"])
    published_at = _message_date(message)
    title = str(subscription.get("title") or subscription.get("folder") or "")
    if source_type == "saved":
        origin_label = f"来源: {title or '收藏夹'}"
    elif source_type == "private":
        origin_label = f"私聊: {title}"
    else:
        origin_label = f"频道: {title}"
    return "\n".join([
        origin_label,
        f"发布时间: {published_at.isoformat(timespec='seconds')}",
        f"消息 ID: {message_id}",
        f"消息链接: {_message_link(chat_id, username, message_id, source_type)}",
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


def _make_tasks(
    subscription: dict[str, Any], message: Any, group_info: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    message_id = int(getattr(message, "id", 0) or 0)
    chat_id = int(subscription["chat_id"])
    group_key = task_group_key(chat_id, message_id, getattr(message, "media_group_id", None))
    allowed_types = set(subscription.get("media_types") or [])
    include = {str(value).lower().lstrip(".") for value in subscription.get("include_extensions") or []}
    exclude = {str(value).lower().lstrip(".") for value in subscription.get("exclude_extensions") or []}
    group_ts = float((group_info or {}).get("group_published_at") or _message_date(message).timestamp())
    folder_name = str((group_info or {}).get("folder") or message_folder(message, message_id))
    published_at = _message_date(message)
    group_dt = datetime.fromtimestamp(group_ts).astimezone()
    relative_folder = f"{subscription['folder']}/{group_dt.strftime('%Y-%m')}"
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
            "published_at": group_ts,
            "group_published_at": group_ts,
            "group_key": group_key,
            "media_group_id": str(getattr(message, "media_group_id", "") or ""),
            "message_folder": folder_name,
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


_GROUP_CACHE: dict[tuple[int, str], tuple[float, dict[str, Any]]] = {}


async def _group_metadata(
    client: Any, chat_id: int, group_messages: list[Any], sample_message: Any
) -> dict[str, Any]:
    group_key = task_group_key(chat_id, sample_message.id, getattr(sample_message, "media_group_id", None))
    cached = _GROUP_CACHE.get((chat_id, group_key))
    if cached and time.monotonic() - cached[0] < 1800 and _message_body_any(cached[1]):
        return cached[1]

    members = list(group_messages)
    media_group_id = str(getattr(sample_message, "media_group_id", "") or "").strip()
    if media_group_id and hasattr(client, "get_media_group"):
        try:
            fetched = await client.get_media_group(chat_id, int(sample_message.id))
            if isinstance(fetched, list) and fetched:
                merged = {int(m.id): m for m in members}
                for item in fetched:
                    if str(getattr(item, "media_group_id", "") or "") == media_group_id:
                        merged[int(item.id)] = item
                members = [merged[k] for k in sorted(merged)]
        except Exception:
            pass
    info = _group_info_from_messages(members, int(sample_message.id))
    info["group_key"] = group_key
    if len(_GROUP_CACHE) > 1000:
        oldest = sorted(_GROUP_CACHE.items(), key=lambda pair: pair[1][0])[:200]
        for key, _ in oldest:
            _GROUP_CACHE.pop(key, None)
    _GROUP_CACHE[(chat_id, group_key)] = (time.monotonic(), info)
    return info


def _message_body_any(info: dict[str, Any]) -> bool:
    return bool(str(info.get("body") or "").strip())


def _in_chat(message: Any, chat_id: int) -> bool:
    chat = getattr(message, "chat", None)
    peer_id = getattr(chat, "id", None)
    return peer_id is None or int(peer_id) == int(chat_id)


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
        and _in_chat(item, chat_id)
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
        collected.extend(
            item for item in page
            if live_cursor < int(item.id) <= upper_id and _in_chat(item, chat_id)
        )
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
    chat_id = int(subscription["chat_id"])
    valid = [
        m for m in messages
        if not getattr(m, "empty", False) and not getattr(m, "service", False) and _in_chat(m, chat_id)
    ]
    by_group: dict[str, list[Any]] = {}
    for message in valid:
        key = task_group_key(chat_id, int(message.id), getattr(message, "media_group_id", None))
        by_group.setdefault(key, []).append(message)

    for group_messages in by_group.values():
        sample = min(group_messages, key=lambda item: int(item.id))
        group_info = await _group_metadata(client, chat_id, group_messages, sample)
        for message in group_messages:
            tasks.extend(_make_tasks(subscription, message, group_info))
    return tasks, cursors
