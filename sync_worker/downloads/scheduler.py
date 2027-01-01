from __future__ import annotations

import asyncio
import shutil
import time
from typing import Any

import database as db
from pyrogram.errors import FloodPremiumWait, FloodWait
from telegram_runtime import state as telegram_state
from sync_worker.downloads.files import download_file, ensure_download_dir, sanitize_name
from sync_worker.downloads.source import MEDIA_TYPES, SOURCE_TYPES, resolve_source, scan_page


DEFAULT_RETRIES = 3
scheduler_task: asyncio.Task | None = None
scanner_task: asyncio.Task | None = None
active_workers: dict[asyncio.Task, int] = {}
shutdown_event = asyncio.Event()
live_progress: dict[int, dict[str, float]] = {}
_storage_warning = ""
account_status: dict[int, str] = {}


def _ready_client():
    client = getattr(telegram_state, "pyro_user_app", None)
    return client if getattr(client, "is_initialized", False) else None


def owner_id() -> int:
    client = _ready_client()
    return int(getattr(getattr(client, "me", None), "id", 0) or 0)


async def start() -> None:
    global scheduler_task, scanner_task
    shutdown_event.clear()
    if scheduler_task is None or scheduler_task.done():
        scheduler_task = asyncio.create_task(run_scheduler(), name="download-scheduler")
    if scanner_task is None or scanner_task.done():
        scanner_task = asyncio.create_task(run_scanner(), name="download-scanner")


async def stop() -> None:
    global scheduler_task, scanner_task
    shutdown_event.set()
    tasks = [task for task in (scheduler_task, scanner_task, *active_workers) if task is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    scheduler_task = None
    scanner_task = None
    active_workers.clear()
    live_progress.clear()
    await db.requeue_all_downloading_tasks()


async def restart_after_login() -> None:
    await stop()
    await start()


def _subscription_view(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, **(row.get("options") or {}), "owner_user_id": int(row["owner_user_id"])}


async def _scan_subscription(client: Any, row: dict[str, Any]) -> None:
    subscription = _subscription_view(row)
    if not subscription["enabled"] or shutdown_event.is_set():
        return
    mode = subscription.get("mode")
    if mode in {"both", "history"} and not subscription["history_done"]:
        tasks, cursors = await scan_page(client, subscription, live=False)
        await db.save_download_scan(
            row["id"], cursors, [_with_ids(subscription, task, live=False) for task in tasks]
        )
    if mode in {"both", "realtime"}:
        tasks, cursors = await scan_page(client, subscription, live=True)
        await db.save_download_scan(
            row["id"], cursors, [_with_ids(subscription, task, live=True) for task in tasks]
        )


def _with_ids(subscription: dict[str, Any], task: dict[str, Any], *, live: bool) -> dict[str, Any]:
    return {
        **task,
        "owner_user_id": int(subscription["owner_user_id"]),
        "chat_id": int(subscription["chat_id"]),
        "subscription_id": int(subscription["id"]),
        "live": live,
    }


async def run_scanner() -> None:
    while not shutdown_event.is_set():
        interval = 10
        client = None
        current_owner = 0
        indexing_progress = False
        try:
            settings = await db.get_download_settings()
            interval = max(5, int(settings["poll_seconds"]))
            client = _ready_client()
            current_owner = owner_id()
            if client is not None and current_owner > 0:
                from sync_worker.downloads.migration import migrate_owner, needs_migration
                if await needs_migration(current_owner):
                    account_status[current_owner] = "正在迁移下载目录"
                    try:
                        await migrate_owner(client, current_owner)
                    except Exception as exc:
                        account_status[current_owner] = f"下载目录迁移失败: {exc}"
                        await asyncio.sleep(interval)
                        continue
                account_status.pop(current_owner, None)
                subscriptions = await db.list_download_subscriptions(current_owner)
                for subscription in subscriptions:
                    if shutdown_event.is_set() or _ready_client() is not client or owner_id() != current_owner:
                        break
                    if not subscription["enabled"]:
                        continue
                    try:
                        await _scan_subscription(client, subscription)
                        if not subscription["history_done"]:
                            indexing_progress = True
                    except Exception as exc:
                        await db.set_download_subscription_error(subscription["id"], str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await db.add_sys_log("ERROR", f"本地下载扫描异常: {exc}")
        if indexing_progress and await history_index_pending(current_owner):
            await asyncio.sleep(0.1)
        else:
            await asyncio.sleep(interval)


async def history_index_pending(owner: int) -> bool:
    rows = await db.list_download_subscriptions(owner)
    return any(
        row["enabled"] and not row["history_done"]
        and row["options"].get("mode") in {"history", "both"}
        for row in rows
    )


def _on_worker_done(worker: asyncio.Task) -> None:
    active_workers.pop(worker, None)
    if not worker.cancelled():
        try:
            worker.exception()
        except Exception:
            pass


def _prune_finished_workers() -> None:
    for worker in tuple(active_workers):
        if worker.done():
            _on_worker_done(worker)


async def run_scheduler() -> None:
    global _storage_warning
    while not shutdown_event.is_set():
        try:
            current_owner = owner_id()
            if current_owner <= 0 or _ready_client() is None:
                await asyncio.sleep(2)
                continue
            settings = await db.get_download_settings()
            min_free_bytes = int(float(settings["min_free_gb"]) * 1024 ** 3)
            try:
                root = ensure_download_dir()
                free_bytes = shutil.disk_usage(root).free
                storage_problem = ""
                if free_bytes < min_free_bytes:
                    storage_problem = f"本地下载已暂停: 剩余空间低于 {settings['min_free_gb']} GB"
            except (OSError, RuntimeError) as exc:
                storage_problem = f"本地下载已暂停: {exc}"
            if storage_problem:
                if storage_problem != _storage_warning:
                    await db.add_sys_log("WARNING", storage_problem)
                    _storage_warning = storage_problem
                await asyncio.sleep(10)
                continue
            _storage_warning = ""

            _prune_finished_workers()
            from sync_worker.downloads.migration import migrate_owner, needs_migration
            if await needs_migration(current_owner):
                client = _ready_client()
                if client is not None:
                    try:
                        await migrate_owner(client, current_owner)
                    except Exception as exc:
                        await db.add_sys_log("ERROR", f"本地下载迁移异常: {exc}")
                await asyncio.sleep(1)
                continue
            if await history_index_pending(current_owner):
                await asyncio.sleep(1)
                continue
            concurrency = int(settings["concurrency"])
            while len(active_workers) < concurrency and not shutdown_event.is_set():
                task = await db.claim_download_task(current_owner, require_prepared=True)
                if task is None or owner_id() != current_owner:
                    if task is not None:
                        await db.requeue_download_task(task["id"], task["attempts"], "账号已切换")
                    break
                worker = asyncio.create_task(
                    _run_worker(task, settings), name=f"download-task-{task['id']}"
                )
                active_workers[worker] = int(task["subscription_id"])
                worker.add_done_callback(_on_worker_done)
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await db.add_sys_log("ERROR", f"本地下载调度异常: {exc}")
            await asyncio.sleep(5)


async def _run_worker(task: dict[str, Any], settings: dict[str, Any]) -> None:
    task_id = int(task["id"])
    attempts = int(task["attempts"])
    try:
        await _process_task(task, settings)
    finally:
        live_progress.pop(task_id, None)
        current = await db.get_download_task(task_id)
        if current and current["status"] == "downloading":
            await db.requeue_download_task(task_id, attempts, "下载已暂停")


async def _process_task(task: dict[str, Any], settings: dict[str, Any]) -> None:
    task_id = int(task["id"])
    attempts = int(task["attempts"])
    subscription = await db.get_download_subscription(int(task["subscription_id"]))
    if subscription is None or not subscription["enabled"] or subscription["deleted"]:
        await db.requeue_download_task(task_id, attempts, "订阅已暂停")
        return
    client = _ready_client()
    if client is None:
        await db.requeue_download_task(task_id, attempts, "Telegram 个人账号未登录", retry_at=time.time() + 30)
        return

    try:
        root = ensure_download_dir()
        remaining_bytes = max(0, int(task["size_bytes"]) - int(task.get("downloaded_bytes") or 0))
        min_free_bytes = int(float(settings["min_free_gb"]) * 1024 ** 3)
        if shutil.disk_usage(root).free < min_free_bytes + remaining_bytes:
            await db.requeue_download_task(
                task_id, attempts, "磁盘剩余空间不足，等待空间释放", retry_at=time.time() + 30
            )
            return

        messages = await client.get_messages(int(task["chat_id"]), int(task["message_id"]))
        message = messages[0] if isinstance(messages, list) and messages else messages
        if message is None or getattr(message, "empty", False):
            await db.mark_download_task_failed(task_id, attempts, "源消息不存在或已被删除")
            return

        live_progress[task_id] = {
            "downloaded_bytes": int(task.get("downloaded_bytes") or 0),
            "speed_bps": 0.0,
            "updated_at": time.monotonic(),
        }

        def report_progress(downloaded_bytes: int) -> None:
            entry = live_progress[task_id]
            now = time.monotonic()
            elapsed = max(0.1, now - entry["updated_at"])
            entry["speed_bps"] = max(0.0, (int(downloaded_bytes) - entry["downloaded_bytes"]) / elapsed)
            entry["downloaded_bytes"] = int(downloaded_bytes)
            entry["updated_at"] = now

        async def save_checkpoint(downloaded_bytes: int, file_path: str, publish_hash: str) -> None:
            await db.update_download_progress(task_id, attempts, downloaded_bytes, file_path, publish_hash)

        result_path = await download_file(
            client,
            message,
            task,
            checkpoint=save_checkpoint,
            progress=report_progress,
            min_free_bytes=min_free_bytes,
        )
        current = await db.get_download_task(task_id)
        finished = await db.mark_download_task_done(
            task_id, attempts, result_path, str((current or {}).get("publish_hash") or "")
        )
        if finished:
            await db.add_msg_log("DOWNLOAD_DONE", f"消息ID:{task['message_id']} | 文件:{result_path}")
    except asyncio.CancelledError:
        raise
    except (FloodWait, FloodPremiumWait) as exc:
        seconds = max(1, int(getattr(exc, "value", 0) or 0))
        await db.requeue_download_task(
            task_id, attempts, f"Telegram 限速，等待 {seconds} 秒后继续",
            retry_at=time.time() + seconds + 1, refund_attempt=True,
        )
        await db.add_msg_log("DOWNLOAD_FLOOD_WAIT", f"消息ID:{task['message_id']} | Telegram 限速 {seconds} 秒")
    except ValueError as exc:
        await db.mark_download_task_failed(task_id, attempts, str(exc))
        await db.add_msg_log("DOWNLOAD_FAILED", f"消息ID:{task['message_id']} | {exc}")
    except Exception as exc:
        retries = int(settings.get("retries", DEFAULT_RETRIES))
        if attempts > retries:
            await db.mark_download_task_failed(task_id, attempts, str(exc))
            await db.add_msg_log("DOWNLOAD_FAILED", f"消息ID:{task['message_id']} | {exc}")
        else:
            delay = min(300, 2 ** attempts)
            await db.requeue_download_task(
                task_id, attempts, f"{exc}，{delay} 秒后重试", retry_at=time.time() + delay
            )


async def get_owned_subscription(subscription_id: int, owner_user_id: int) -> dict[str, Any] | None:
    subscription = await db.get_download_subscription(int(subscription_id))
    if (
        subscription is None
        or int(subscription["owner_user_id"]) != int(owner_user_id)
        or subscription["deleted"]
    ):
        return None
    return subscription


async def pause_subscription(subscription_id: int, owner_user_id: int) -> None:
    if await get_owned_subscription(subscription_id, owner_user_id) is None:
        raise ValueError("下载订阅不存在")
    await db.set_download_subscription_enabled(subscription_id, False, owner_user_id=owner_user_id)
    await db.requeue_subscription_tasks(subscription_id)
    for worker, worker_subscription_id in tuple(active_workers.items()):
        if int(worker_subscription_id) == int(subscription_id):
            worker.cancel()




async def set_subscription_enabled(subscription_id: int, owner_user_id: int, enabled: bool) -> None:
    if await get_owned_subscription(subscription_id, owner_user_id) is None:
        raise ValueError("下载订阅不存在")
    await db.set_download_subscription_enabled(subscription_id, enabled, owner_user_id=owner_user_id)


async def delete_subscription(subscription_id: int, owner_user_id: int) -> bool:
    if await get_owned_subscription(subscription_id, owner_user_id) is None:
        return False
    await pause_subscription(subscription_id, owner_user_id)
    return await db.delete_download_subscription(subscription_id, owner_user_id=owner_user_id)


async def retry_task(task_id: int, owner_user_id: int, *, redownload: bool = False) -> bool:
    return await db.retry_download_task(task_id, owner_user_id=owner_user_id, redownload=redownload)


async def create_subscription(payload: dict[str, Any]) -> dict[str, Any]:
    client = _ready_client()
    owner_user_id = owner_id()
    if client is None or owner_user_id <= 0:
        raise ValueError("请先登录 Telegram 个人账号")
    source = await resolve_source(
        client, payload.get("source") or "", payload.get("source_type") or "channel"
    )
    if client is not _ready_client() or owner_user_id != owner_id():
        raise ValueError("Telegram 账号已切换，请重新添加下载订阅")
    options = _normalize_options(payload)
    options["folder"] = sanitize_name(
        str(payload.get("folder") or source["title"]).strip(), source["title"]
    )
    cursors = {
        "history_cursor": 0,
        "history_done": 1 if options["mode"] == "realtime" else 0,
        "live_cursor": source["latest_id"],
    }
    if options["mode"] in {"both", "history"} and options["history"] == "range":
        end_id = int(options["end_id"]) or source["latest_id"]
        cursors["history_cursor"] = max(0, end_id) + 1
    subscription_id = await db.create_download_subscription(
        owner_user_id,
        source["chat_id"],
        title=source["title"],
        username=source["username"],
        options=options,
        cursors=cursors,
    )
    return await db.get_download_subscription(subscription_id)


def _normalize_options(payload: dict[str, Any]) -> dict[str, Any]:
    source_type = str(payload.get("source_type") or "channel").strip().lower()
    return {
        "source_type": source_type if source_type in SOURCE_TYPES else "channel",
        "mode": payload["mode"],
        "folder": sanitize_name(
            str(payload.get("folder") or payload.get("source") or "").strip().lstrip("@"), "channel"
        ),
        "history": payload["history"],
        "start_id": max(0, int(payload.get("start_id") or 0)),
        "end_id": max(0, int(payload.get("end_id") or 0)),
        "media_types": list(dict.fromkeys(
            value for value in payload.get("media_types") or [] if value in MEDIA_TYPES
        )),
        "include_extensions": [
            str(value).strip().lstrip(".").lower()
            for value in payload.get("include_extensions") or [] if str(value).strip()
        ],
        "exclude_extensions": [
            str(value).strip().lstrip(".").lower()
            for value in payload.get("exclude_extensions") or [] if str(value).strip()
        ],
        "min_bytes": max(0, int(payload.get("min_bytes") or 0)),
        "max_bytes": max(0, int(payload.get("max_bytes") or 0)),
        "save_caption": bool(payload.get("save_caption", True)),
    }
