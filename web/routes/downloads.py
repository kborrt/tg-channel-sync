from __future__ import annotations

import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import database as db
from sync_worker.downloads import scheduler
from sync_worker.downloads.files import ensure_download_dir, sanitize_name


def _parse_local_date(value: str, *, end_of_day: bool = False) -> float:
    try:
        parsed = datetime.strptime(value.strip(), "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式必须为 YYYY-MM-DD") from exc
    if end_of_day:
        parsed = parsed + timedelta(days=1) - timedelta(milliseconds=1)
    return parsed.astimezone().timestamp()
from sync_worker.downloads.source import (
    MEDIA_TYPES,
    SOURCE_TYPES,
    _latest_message_id,
    subscription_source_type,
)


router = APIRouter(prefix="/api/downloads", tags=["downloads"])


class SubscriptionPayload(BaseModel):
    source: str = Field(default="", max_length=300)
    source_type: Literal["channel", "saved", "private"] = "channel"
    folder: str = Field(default="", max_length=100)
    mode: Literal["both", "history", "realtime"] = "both"
    history: Literal["recent", "all", "range"] = "recent"
    start_id: int = Field(default=0, ge=0)
    end_id: int = Field(default=0, ge=0)
    media_types: list[str] = Field(default_factory=list)
    include_extensions: list[str] = Field(default_factory=list)
    exclude_extensions: list[str] = Field(default_factory=list)
    min_bytes: int = Field(default=0, ge=0)
    max_bytes: int = Field(default=0, ge=0)
    save_caption: bool = True


class SettingsPayload(BaseModel):
    concurrency: int = Field(ge=1, le=8)
    retries: int = Field(ge=0, le=10)
    min_free_gb: float = Field(ge=0, allow_inf_nan=False)
    poll_seconds: int = Field(ge=5, le=3600)


def _validate_subscription(payload: SubscriptionPayload) -> None:
    if payload.source_type not in SOURCE_TYPES:
        raise HTTPException(status_code=400, detail="来源类型无效")
    if payload.source_type != "saved" and not payload.source.strip():
        raise HTTPException(status_code=400, detail="请填写频道或私聊的 ID、@用户名或 t.me 链接")
    if not payload.media_types or any(item not in MEDIA_TYPES for item in payload.media_types):
        raise HTTPException(status_code=400, detail="请至少选择一种有效的媒体类型")
    if payload.max_bytes and payload.min_bytes > payload.max_bytes:
        raise HTTPException(status_code=400, detail="最大文件大小不能小于最小文件大小")
    if payload.history == "range" and payload.end_id and payload.start_id > payload.end_id:
        raise HTTPException(status_code=400, detail="起始消息 ID 不能大于结束消息 ID")


def _serialize_subscription(row: dict, counts: dict[str, int]) -> dict:
    source_type = subscription_source_type(row)
    return {
        **row,
        **(row.get("options") or {}),
        "source_type": source_type,
        "source": (
            "saved" if source_type == "saved"
            else f"@{row['username']}" if row.get("username")
            else str(row.get("chat_id") or "")
        ),
        **counts,
    }


@router.get("")
async def get_downloads():
    current_owner = scheduler.owner_id()
    rows = await db.list_download_subscriptions(current_owner)
    counts = await db.get_download_subscription_counts(current_owner)
    subscriptions = [
        _serialize_subscription(
            row, counts.get(int(row["id"]), {"pending": 0, "downloading": 0, "done": 0, "failed": 0})
        )
        for row in rows
    ]
    download_stats = await db.get_download_stats(current_owner)
    settings = await db.get_download_settings()

    for item in download_stats["active"]:
        progress = scheduler.live_progress.get(int(item["id"]), {})
        item["downloaded_bytes"] = int(progress.get("downloaded_bytes", item["downloaded_bytes"]))
        item["speed_bps"] = (
            float(progress.get("speed_bps", 0.0))
            if time.monotonic() - float(progress.get("updated_at", 0)) < 5 else 0.0
        )
        item["file_name"] = Path(item["file_path"]).name

    download_warning = ""
    free_bytes = 0
    try:
        root = ensure_download_dir()
        free_bytes = shutil.disk_usage(root).free
        if free_bytes < float(settings["min_free_gb"]) * 1024 ** 3:
            download_warning = f"下载目录剩余空间低于 {settings['min_free_gb']} GB，已暂停新任务"
    except (OSError, RuntimeError) as exc:
        download_warning = str(exc)

    return {
        "status": "success",
        "authorized": current_owner > 0,
        "subscriptions": subscriptions,
        "active": download_stats["active"],
        "stats": {
            **{key: value["count"] for key, value in download_stats["stats"].items()},
            "total_bytes": download_stats["stats"]["done"]["bytes"],
            "free_bytes": free_bytes,
        },
        "settings": settings,
        "warning": download_warning or ("" if current_owner > 0 else "请先登录 Telegram 个人账号"),
        "indexing": await scheduler.history_index_pending(current_owner),
        "preparation_status": scheduler.account_status.get(current_owner, ""),
    }


@router.post("/subscriptions")
async def add_subscription(payload: SubscriptionPayload):
    _validate_subscription(payload)
    try:
        ensure_download_dir()
        subscription = await scheduler.create_subscription(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "status": "success",
        "message": "下载订阅已添加",
        "subscription": _serialize_subscription(subscription, {}),
    }


@router.put("/subscriptions/{subscription_id}")
async def update_subscription(subscription_id: int, payload: SubscriptionPayload):
    _validate_subscription(payload)
    current_owner = scheduler.owner_id()
    current = await scheduler.get_owned_subscription(subscription_id, current_owner)
    if current is None:
        raise HTTPException(status_code=404, detail="下载订阅不存在")

    current_options = current["options"] or {}
    options = scheduler._normalize_options(payload.model_dump())
    options["source_type"] = subscription_source_type(current)
    options["folder"] = sanitize_name(str(payload.folder or current["title"]).strip(), current["title"])
    range_changed = any(
        options[key] != current_options.get(key) for key in ("history", "start_id", "end_id")
    )
    wants_history = options["mode"] in {"both", "history"}
    reset_cursor = None
    if wants_history and (range_changed or current["options"].get("mode") == "realtime"):
        reset_cursor = 0
        if options["history"] == "range":
            client = scheduler._ready_client()
            end_id = options["end_id"] or (
                await _latest_message_id(client, int(current["chat_id"])) if client is not None else 0
            )
            reset_cursor = max(0, int(end_id)) + 1
    updated = await db.update_download_options(
        subscription_id,
        owner_user_id=current_owner,
        options=options,
        reset_history_cursor=reset_cursor,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="下载订阅不存在")
    return {"status": "success", "message": "下载订阅已更新"}


@router.post("/subscriptions/{subscription_id}/pause")
async def pause_subscription(subscription_id: int):
    try:
        await scheduler.pause_subscription(subscription_id, scheduler.owner_id())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "success", "message": "下载订阅已暂停"}


@router.post("/subscriptions/{subscription_id}/resume")
async def resume_subscription(subscription_id: int):
    try:
        await scheduler.set_subscription_enabled(subscription_id, scheduler.owner_id(), True)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "success", "message": "下载订阅已恢复"}


@router.delete("/subscriptions/{subscription_id}")
async def delete_subscription(subscription_id: int):
    if not await scheduler.delete_subscription(subscription_id, scheduler.owner_id()):
        raise HTTPException(status_code=404, detail="下载订阅不存在")
    return {"status": "success", "message": "下载订阅已删除，文件与记录保留"}


@router.get("/tasks")
async def get_tasks(
    view: Literal["queue", "records", "failed"] = "queue",
    page: int = 1,
    limit: int = 30,
    subscription_id: int | None = None,
    q: str = "",
    date_from: str = "",
    date_to: str = "",
    focus_id: int | None = None,
):
    if len(q or "") > 100:
        raise HTTPException(status_code=400, detail="搜索关键字不能超过 100 个字符")
    current_owner = scheduler.owner_id()
    safe_limit = min(100, max(1, limit))
    safe_page = max(1, page)
    from_ts = _parse_local_date(date_from) if date_from.strip() else None
    to_ts = _parse_local_date(date_to, end_of_day=True) if date_to.strip() else None
    if from_ts is not None and to_ts is not None and from_ts > to_ts:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")

    focus_page = None
    if focus_id is not None:
        focus_page, items = await db.download_task_focus_page(
            current_owner, view=view, focus_id=focus_id, subscription_id=subscription_id,
            limit=safe_limit, q=q, date_from_ts=from_ts, date_to_ts=to_ts,
        )
        _, total = await db.list_download_tasks(
            current_owner, view=view, subscription_id=subscription_id, limit=safe_limit, offset=0,
            q=q, date_from_ts=from_ts, date_to_ts=to_ts,
        )
    else:
        items, total = await db.list_download_tasks(
            current_owner,
            view=view,
            subscription_id=subscription_id,
            limit=safe_limit,
            offset=(safe_page - 1) * safe_limit,
            q=q,
            date_from_ts=from_ts,
            date_to_ts=to_ts,
        )
    rows = await db.list_download_subscriptions(current_owner, include_deleted=True)
    lookup = {int(row["id"]): row for row in rows}
    for item in items:
        subscription = lookup.get(int(item["subscription_id"]), {})
        options = subscription.get("options") or {}
        item["deleted"] = bool(subscription.get("deleted", True))
        item["subscription_title"] = str(subscription.get("title") or "")
        item["subscription_folder"] = str(options.get("folder") or subscription.get("title") or "")
        item["file_name"] = Path(item["file_path"]).name
        group_ts = float(item.get("group_published_at") or item.get("published_at") or 0)
        item["published_time"] = db.format_published_time(group_ts)
        if item["status"] == "downloading" and int(item["id"]) in scheduler.live_progress:
            progress = scheduler.live_progress[int(item["id"])]
            item["downloaded_bytes"] = int(progress["downloaded_bytes"])
            item["speed_bps"] = float(progress.get("speed_bps", 0.0))
    return {"status": "success", "items": items, "total": total, "focus_page": focus_page}


@router.post("/tasks/{task_id}/retry")
async def retry_task(task_id: int):
    if not await scheduler.retry_task(task_id, scheduler.owner_id()):
        raise HTTPException(status_code=409, detail="任务正在下载或所属订阅已暂停，无法重试")
    return {"status": "success", "message": "任务已重新排队"}


@router.post("/tasks/{task_id}/redownload")
async def redownload_task(task_id: int):
    if not await scheduler.retry_task(task_id, scheduler.owner_id(), redownload=True):
        raise HTTPException(status_code=409, detail="任务正在下载或所属订阅已暂停，无法重新下载")
    return {"status": "success", "message": "任务将重新下载"}


@router.put("/settings")
async def save_settings(payload: SettingsPayload):
    settings = await db.update_download_settings(payload.model_dump())
    return {"status": "success", "message": "下载设置已保存", "settings": settings}
