from __future__ import annotations

import json
import time
import uuid
from typing import Any
from pathlib import Path

from .connection import _execute, _fetchall, _fetchone, _run_in_db


SUBSCRIPTION_COLUMNS = (
    "id, owner_user_id, chat_id, title, username, options, enabled, deleted, "
    "history_cursor, history_done, live_cursor, error"
)
TASK_COLUMNS = (
    "id, subscription_id, owner_user_id, chat_id, message_id, media_index, media_type, "
    "file_unique_id, file_name, file_path, caption_text, size_bytes, downloaded_bytes, "
    "publish_hash, priority, status, attempts, retry_at, error, updated_at, published_at, layout_version"
)
SUBSCRIPTION_KEYS = (
    "id", "owner_user_id", "chat_id", "title", "username", "options", "enabled", "deleted",
    "history_cursor", "history_done", "live_cursor", "error",
)
TASK_KEYS = (
    "id", "subscription_id", "owner_user_id", "chat_id", "message_id", "media_index", "media_type",
    "file_unique_id", "file_name", "file_path", "caption_text", "size_bytes", "downloaded_bytes",
    "publish_hash", "priority", "status", "attempts", "retry_at", "error", "updated_at", "published_at", "layout_version",
)
CURSOR_COLUMNS = ("history_cursor", "history_done", "live_cursor")


async def resolve_message_directory(connection, task: dict[str, Any]) -> str:
    from sync_worker.downloads.files import ensure_download_dir, sanitize_name, _safe_target, MAX_NAME_BYTES

    identity = (int(task["owner_user_id"]), int(task["chat_id"]), int(task["message_id"]))
    row = await (await connection.execute(
        "SELECT directory FROM download_message_dirs WHERE owner_user_id=? AND chat_id=? AND message_id=?", identity,
    )).fetchone()
    root = ensure_download_dir()
    if row:
        _safe_target(root, row[0])
        return row[0]
    parent = Path(task["file_path"]).parent.as_posix()
    base = sanitize_name(task.get("message_folder", ""), f"消息_{identity[2]}")
    suffix = ""
    while True:
        prefix = base
        while len((prefix + suffix).encode("utf-8")) > MAX_NAME_BYTES:
            prefix = prefix[:-1]
        directory = f"{parent}/{prefix}{suffix}"
        target = _safe_target(root, directory)
        occupied = await (await connection.execute(
            "SELECT 1 FROM download_message_dirs WHERE directory=?", (directory,),
        )).fetchone()
        if not occupied and not target.exists():
            try:
                target.mkdir(parents=True, exist_ok=False)
            except FileExistsError:
                suffix = f"_{identity[2]}" if not suffix else f"_{identity[2]}_{uuid.uuid4().hex[:8]}"
                continue
            await connection.execute("INSERT INTO download_message_dirs VALUES (?,?,?,?)", (*identity, directory))
            return directory
        suffix = f"_{identity[2]}" if not suffix else f"_{identity[2]}_{uuid.uuid4().hex[:8]}"


def _row_to_subscription(row) -> dict[str, Any]:
    values = dict(zip(SUBSCRIPTION_KEYS, row))
    values["options"] = json.loads(values["options"] or "{}")
    for key in ("enabled", "deleted", "history_done"):
        values[key] = bool(values[key])
    return values


def _row_to_task(row) -> dict[str, Any]:
    return dict(zip(TASK_KEYS, row))


async def create_download_subscription(
    owner_user_id: int,
    chat_id: int,
    *,
    title: str,
    username: str,
    options: dict[str, Any],
    cursors: dict[str, int],
) -> int:
    async def action(connection):
        await connection.execute(
            "INSERT INTO download_subscriptions "
            "(owner_user_id, chat_id, title, username, options, history_cursor, history_done, live_cursor) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_user_id, chat_id) DO UPDATE SET "
            "title = excluded.title, username = excluded.username, options = excluded.options, "
            "enabled = 1, deleted = 0, history_cursor = excluded.history_cursor, "
            "history_done = excluded.history_done, live_cursor = excluded.live_cursor, error = ''",
            (
                int(owner_user_id), int(chat_id), str(title), str(username),
                json.dumps(options, ensure_ascii=False, sort_keys=True),
                int(cursors.get("history_cursor", 0)),
                int(cursors.get("history_done", 0)),
                int(cursors.get("live_cursor", 0)),
            ),
        )
        row = await (await connection.execute(
            "SELECT id FROM download_subscriptions WHERE owner_user_id = ? AND chat_id = ?",
            (int(owner_user_id), int(chat_id)),
        )).fetchone()
        return int(row[0])

    return int(await _run_in_db(action, commit=True))


async def get_download_subscription(subscription_id: int) -> dict[str, Any] | None:
    row = await _fetchone(
        f"SELECT {SUBSCRIPTION_COLUMNS} FROM download_subscriptions WHERE id = ?",
        (int(subscription_id),),
    )
    return _row_to_subscription(row) if row else None


async def list_download_subscriptions(
    owner_user_id: int, *, include_deleted: bool = False
) -> list[dict[str, Any]]:
    deleted_clause = "" if include_deleted else " AND deleted = 0"
    rows = await _fetchall(
        f"SELECT {SUBSCRIPTION_COLUMNS} FROM download_subscriptions "
        f"WHERE owner_user_id = ?{deleted_clause} ORDER BY id",
        (int(owner_user_id),),
    )
    return [_row_to_subscription(row) for row in rows]


async def update_download_options(
    subscription_id: int,
    *,
    owner_user_id: int,
    options: dict[str, Any],
    reset_history_cursor: int | None = None,
) -> bool:
    assignments = "options = ?, error = ''"
    values: list[Any] = [json.dumps(options, ensure_ascii=False, sort_keys=True)]
    if reset_history_cursor is not None:
        assignments += ", history_cursor = ?, history_done = 0"
        values.append(int(reset_history_cursor))
    values.extend((int(subscription_id), int(owner_user_id)))

    async def action(connection):
        cursor = await connection.execute(
            "UPDATE download_subscriptions SET " + assignments +
            " WHERE id = ? AND owner_user_id = ? AND deleted = 0",
            tuple(values),
        )
        return cursor.rowcount > 0

    return bool(await _run_in_db(action, commit=True))


async def set_download_subscription_enabled(
    subscription_id: int, enabled: bool, *, owner_user_id: int
) -> None:
    await _execute(
        "UPDATE download_subscriptions SET enabled = ?, error = '' "
        "WHERE id = ? AND owner_user_id = ? AND deleted = 0",
        (1 if enabled else 0, int(subscription_id), int(owner_user_id)),
        commit=True,
    )


async def delete_download_subscription(subscription_id: int, *, owner_user_id: int) -> bool:
    async def action(connection):
        cursor = await connection.execute(
            "UPDATE download_subscriptions SET deleted = 1, enabled = 0 "
            "WHERE id = ? AND owner_user_id = ? AND deleted = 0",
            (int(subscription_id), int(owner_user_id)),
        )
        if cursor.rowcount:
            await connection.execute(
                "UPDATE download_tasks SET status = 'pending', retry_at = 0, error = '' "
                "WHERE subscription_id = ? AND status = 'downloading'",
                (int(subscription_id),),
            )
        return cursor.rowcount > 0

    return bool(await _run_in_db(action, commit=True))


async def set_download_subscription_error(subscription_id: int, error: str) -> None:
    await _execute(
        "UPDATE download_subscriptions SET error = ? WHERE id = ?",
        (str(error or "")[:2000], int(subscription_id)),
        commit=True,
    )


async def save_download_scan(
    subscription_id: int, cursors: dict[str, int], tasks: list[dict[str, Any]]
) -> None:
    async def action(connection):
        sets = ["error = ''"]
        values: list[Any] = []
        for key in CURSOR_COLUMNS:
            if key in cursors:
                sets.append(f"{key} = ?")
                values.append(int(cursors[key]))
        values.append(int(subscription_id))
        await connection.execute(
            f"UPDATE download_subscriptions SET {', '.join(sets)} WHERE id = ?",
            tuple(values),
        )
        for task in tasks:
            existing = await (await connection.execute(
                "SELECT id FROM download_tasks WHERE owner_user_id=? AND chat_id=? AND message_id=? AND media_index=?",
                (int(task["owner_user_id"]), int(task["chat_id"]), int(task["message_id"]), int(task.get("media_index", 0))),
            )).fetchone()
            if existing:
                continue
            assigned_path = str(task["file_path"])
            if "message_folder" in task:
                directory = await resolve_message_directory(connection, task)
                assigned_path = f"{directory}/{Path(assigned_path).name}"
            if task.get("status", "pending") == "pending":
                original_path = Path(assigned_path)
                sequence = 0
                while True:
                    candidate = assigned_path if sequence == 0 else original_path.with_name(
                        f"{original_path.stem}-{sequence}{original_path.suffix}"
                    ).as_posix()
                    conflict = await (await connection.execute(
                        "SELECT 1 FROM download_tasks WHERE owner_user_id = ? "
                        "AND status IN ('pending', 'downloading', 'done') AND file_path = ? LIMIT 1",
                        (int(task["owner_user_id"]), candidate),
                    )).fetchone()
                    if not conflict:
                        if "message_folder" in task:
                            from sync_worker.downloads.files import ensure_download_dir, _safe_target
                            target = _safe_target(ensure_download_dir(), candidate)
                            if target.exists():
                                sequence += 1
                                continue
                        assigned_path = candidate
                        break
                    sequence += 1
            await connection.execute(
                "INSERT OR IGNORE INTO download_tasks "
                "(subscription_id, owner_user_id, chat_id, message_id, media_index, media_type, "
                "file_unique_id, file_name, file_path, caption_text, size_bytes, priority, status, error, published_at, layout_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    int(subscription_id), int(task["owner_user_id"]), int(task["chat_id"]),
                    int(task["message_id"]), int(task.get("media_index", 0)), str(task["media_type"]),
                    str(task.get("file_unique_id") or ""), Path(assigned_path).name, assigned_path,
                    str(task.get("caption_text") or ""), int(task.get("size_bytes") or 0),
                    1 if task.get("live") else 0, str(task.get("status") or "pending"),
                    str(task.get("error") or ""),
                    float(task.get("published_at") or time.time()),
                ),
            )

    await _run_in_db(action, commit=True)


async def claim_download_task(owner_user_id: int, *, require_prepared: bool = False) -> dict[str, Any] | None:
    async def action(connection):
        if require_prepared:
            unprepared = await (await connection.execute(
                "SELECT 1 FROM download_tasks WHERE owner_user_id=? AND layout_version=0 "
                "UNION ALL SELECT 1 FROM download_subscriptions WHERE owner_user_id=? AND enabled=1 "
                "AND deleted=0 AND history_done=0 AND json_extract(options,'$.mode') IN ('history','both') LIMIT 1",
                (owner_user_id, owner_user_id),
            )).fetchone()
            if unprepared:
                return None
        cursor = await connection.execute(
            "SELECT task.id FROM download_tasks AS task "
            "JOIN download_subscriptions AS subscription ON subscription.id = task.subscription_id "
            "WHERE task.owner_user_id = ? AND task.status = 'pending' "
            "AND subscription.enabled = 1 AND subscription.deleted = 0 "
            "AND (task.retry_at = 0 OR task.retry_at <= ?) "
            "ORDER BY task.published_at, task.chat_id, task.message_id, task.media_index, task.id LIMIT 1",
            (int(owner_user_id), time.time()),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        updated = await connection.execute(
            "UPDATE download_tasks SET status = 'downloading', attempts = attempts + 1, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'pending'",
            (row[0],),
        )
        if not updated.rowcount:
            return None
        result = await (await connection.execute(
            f"SELECT {TASK_COLUMNS} FROM download_tasks WHERE id = ?", (row[0],)
        )).fetchone()
        return result

    row = await _run_in_db(action, commit=True)
    return _row_to_task(row) if row else None


async def get_download_task(task_id: int, *, owner_user_id: int | None = None) -> dict[str, Any] | None:
    owner_clause = " AND owner_user_id = ?" if owner_user_id is not None else ""
    parameters = (int(task_id), int(owner_user_id)) if owner_user_id is not None else (int(task_id),)
    row = await _fetchone(
        f"SELECT {TASK_COLUMNS} FROM download_tasks WHERE id = ?{owner_clause}", parameters
    )
    return _row_to_task(row) if row else None


async def list_download_tasks(
    owner_user_id: int,
    *,
    view: str = "queue",
    subscription_id: int | None = None,
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    status_clause = {
        "queue": " AND status IN ('pending','downloading')",
        "records": "",
        "failed": " AND status = 'failed'",
    }.get(view, "")
    subscription_clause = " AND subscription_id = ?" if subscription_id is not None else ""
    parameters: list[Any] = [int(owner_user_id)]
    if subscription_id is not None:
        parameters.append(int(subscription_id))
    rows = await _fetchall(
        f"SELECT {TASK_COLUMNS} FROM download_tasks "
        f"WHERE owner_user_id = ?{status_clause}{subscription_clause} "
        "ORDER BY published_at, chat_id, message_id, media_index, id LIMIT ? OFFSET ?",
        tuple(parameters + [max(1, int(limit)), max(0, int(offset))]),
    )
    count_row = await _fetchone(
        f"SELECT COUNT(*) FROM download_tasks WHERE owner_user_id = ?{status_clause}{subscription_clause}",
        tuple(parameters),
    )
    return [_row_to_task(row) for row in rows], int(count_row[0] if count_row else 0)


async def _update_running_task(
    task_id: int, attempts: int, assignments: str, values: tuple[Any, ...]
) -> bool:
    async def action(connection):
        cursor = await connection.execute(
            f"UPDATE download_tasks SET {assignments} "
            "WHERE id = ? AND status = 'downloading' AND attempts = ?",
            (*values, int(task_id), int(attempts)),
        )
        return cursor.rowcount > 0

    return bool(await _run_in_db(action, commit=True))


async def update_download_progress(
    task_id: int, attempts: int, downloaded_bytes: int, file_path: str, publish_hash: str
) -> bool:
    return await _update_running_task(
        task_id,
        attempts,
        "downloaded_bytes = ?, file_path = ?, publish_hash = ?, updated_at = CURRENT_TIMESTAMP",
        (max(0, int(downloaded_bytes)), str(file_path), str(publish_hash or "")),
    )


async def mark_download_task_done(task_id: int, attempts: int, file_path: str, publish_hash: str) -> bool:
    return await _update_running_task(
        task_id,
        attempts,
        "status = 'done', downloaded_bytes = size_bytes, file_path = ?, publish_hash = ?, "
        "error = '', retry_at = 0, updated_at = CURRENT_TIMESTAMP",
        (str(file_path), str(publish_hash or "")),
    )


async def mark_download_task_failed(task_id: int, attempts: int, error: str) -> bool:
    return await _update_running_task(
        task_id,
        attempts,
        "status = 'failed', error = ?, retry_at = 0, updated_at = CURRENT_TIMESTAMP",
        (str(error or "")[:2000],),
    )


async def requeue_download_task(
    task_id: int, attempts: int, error: str = "", *, retry_at: float = 0
) -> bool:
    return await _update_running_task(
        task_id,
        attempts,
        "status = 'pending', error = ?, retry_at = ?, updated_at = CURRENT_TIMESTAMP",
        (str(error or "")[:2000], float(retry_at)),
    )


async def requeue_subscription_tasks(subscription_id: int) -> None:
    await _execute(
        "UPDATE download_tasks SET status = 'pending', retry_at = 0, updated_at = CURRENT_TIMESTAMP "
        "WHERE subscription_id = ? AND status = 'downloading'",
        (int(subscription_id),),
        commit=True,
    )


async def requeue_all_downloading_tasks() -> None:
    await _execute(
        "UPDATE download_tasks SET status = 'pending', retry_at = 0, updated_at = CURRENT_TIMESTAMP "
        "WHERE status = 'downloading'",
        commit=True,
    )


async def retry_download_task(
    task_id: int, *, owner_user_id: int, redownload: bool = False
) -> bool:
    async def action(connection):
        cursor = await connection.execute(
            "UPDATE download_tasks SET status = 'pending', error = '', retry_at = 0, attempts = 0, "
            "downloaded_bytes = CASE WHEN ? THEN 0 ELSE downloaded_bytes END, "
            "publish_hash = CASE WHEN ? THEN '' ELSE publish_hash END, updated_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND owner_user_id = ? AND status IN ('pending', 'done', 'failed') "
            "AND EXISTS (SELECT 1 FROM download_subscriptions AS subscription "
            "WHERE subscription.id = download_tasks.subscription_id "
            "AND subscription.owner_user_id = ? AND subscription.enabled = 1 AND subscription.deleted = 0)",
            (
                1 if redownload else 0,
                1 if redownload else 0,
                int(task_id),
                int(owner_user_id),
                int(owner_user_id),
            ),
        )
        return cursor.rowcount > 0

    return bool(await _run_in_db(action, commit=True))


async def get_download_settings() -> dict[str, Any]:
    row = await _fetchone(
        "SELECT concurrency, retries, min_free_gb, poll_seconds FROM download_settings WHERE id = 1"
    )
    if not row:
        return {"concurrency": 2, "retries": 3, "min_free_gb": 50, "poll_seconds": 30}
    return dict(zip(("concurrency", "retries", "min_free_gb", "poll_seconds"), row))


async def update_download_settings(values: dict[str, Any]) -> dict[str, Any]:
    merged = {**await get_download_settings(), **values}
    await _execute(
        "UPDATE download_settings SET concurrency = ?, retries = ?, min_free_gb = ?, poll_seconds = ? WHERE id = 1",
        (
            max(1, min(8, int(merged["concurrency"]))),
            max(0, min(10, int(merged["retries"]))),
            max(0.0, float(merged["min_free_gb"])),
            max(5, min(3600, int(merged["poll_seconds"]))),
        ),
        commit=True,
    )
    return await get_download_settings()


async def get_download_stats(owner_user_id: int) -> dict[str, Any]:
    rows = await _fetchall(
        "SELECT status, COUNT(*), COALESCE(SUM(size_bytes), 0) FROM download_tasks "
        "WHERE owner_user_id = ? GROUP BY status",
        (int(owner_user_id),),
    )
    totals = {status: (int(count), int(size)) for status, count, size in rows}
    active_rows = await _fetchall(
        f"SELECT {TASK_COLUMNS} FROM download_tasks "
        "WHERE owner_user_id = ? AND status = 'downloading' ORDER BY published_at, chat_id, message_id, media_index, id",
        (int(owner_user_id),),
    )
    return {
        "stats": {
            status: {"count": totals.get(status, (0, 0))[0], "bytes": totals.get(status, (0, 0))[1]}
            for status in ("pending", "downloading", "done", "failed")
        },
        "active": [_row_to_task(row) for row in active_rows],
    }


async def get_download_subscription_counts(owner_user_id: int) -> dict[int, dict[str, int]]:
    rows = await _fetchall(
        "SELECT subscription_id, status, COUNT(*) FROM download_tasks "
        "WHERE owner_user_id = ? GROUP BY subscription_id, status",
        (int(owner_user_id),),
    )
    counts: dict[int, dict[str, int]] = {}
    for subscription_id, status, count in rows:
        bucket = counts.setdefault(
            int(subscription_id), {"pending": 0, "downloading": 0, "done": 0, "failed": 0}
        )
        if status in {"pending", "downloading", "done", "failed"}:
            bucket[status] += int(count)
    return counts
