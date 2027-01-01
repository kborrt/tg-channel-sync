from __future__ import annotations

import json
import time
import uuid
from typing import Any
from pathlib import Path
from datetime import datetime

from .connection import _execute, _fetchall, _fetchone, _run_in_db


def task_group_key(chat_id: int, message_id: int, media_group_id: Any = None) -> str:
    value = str(media_group_id or "").strip()
    return f"g:{value}" if value else f"m:{int(message_id)}"


SUBSCRIPTION_COLUMNS = (
    "id, owner_user_id, chat_id, title, username, options, enabled, deleted, "
    "history_cursor, history_done, live_cursor, error"
)
TASK_COLUMNS = (
    "id, subscription_id, owner_user_id, chat_id, message_id, media_index, media_type, "
    "file_unique_id, file_name, file_path, caption_text, size_bytes, downloaded_bytes, "
    "publish_hash, priority, status, attempts, retry_at, error, updated_at, published_at, layout_version, "
    "group_key, group_published_at, group_checked, media_group_id"
)
SUBSCRIPTION_KEYS = (
    "id", "owner_user_id", "chat_id", "title", "username", "options", "enabled", "deleted",
    "history_cursor", "history_done", "live_cursor", "error",
)
TASK_KEYS = (
    "id", "subscription_id", "owner_user_id", "chat_id", "message_id", "media_index", "media_type",
    "file_unique_id", "file_name", "file_path", "caption_text", "size_bytes", "downloaded_bytes",
    "publish_hash", "priority", "status", "attempts", "retry_at", "error", "updated_at", "published_at", "layout_version",
    "group_key", "group_published_at", "group_checked", "media_group_id",
)
CURSOR_COLUMNS = ("history_cursor", "history_done", "live_cursor")


async def resolve_message_directory(connection, task: dict[str, Any]) -> str:
    from sync_worker.downloads.files import ensure_download_dir, sanitize_name, _safe_target, MAX_NAME_BYTES

    owner_id = int(task["owner_user_id"])
    chat_id = int(task["chat_id"])
    message_id = int(task["message_id"])
    group_key = str(task.get("group_key") or "") or task_group_key(chat_id, message_id)
    row = await (await connection.execute(
        "SELECT directory FROM download_group_dirs WHERE owner_user_id=? AND chat_id=? AND group_key=?",
        (owner_id, chat_id, group_key),
    )).fetchone()
    root = ensure_download_dir()
    if row:
        _safe_target(root, row[0])
        return row[0]

    legacy_directory = task.get("legacy_directory")
    if legacy_directory:
        safe_dir = _safe_target(root, legacy_directory)
        if safe_dir.is_dir() and not safe_dir.is_symlink():
            claimed = await (await connection.execute(
                "SELECT 1 FROM download_group_dirs WHERE owner_user_id=? AND chat_id=? AND directory=?",
                (owner_id, chat_id, legacy_directory),
            )).fetchone()
            if not claimed:
                await connection.execute(
                    "INSERT OR IGNORE INTO download_group_dirs(owner_user_id,chat_id,group_key,directory) VALUES (?,?,?,?)",
                    (owner_id, chat_id, group_key, legacy_directory),
                )
                return legacy_directory

    parent = Path(task["file_path"]).parent.as_posix()
    base = sanitize_name(task.get("message_folder", ""), f"消息_{message_id}")
    suffix = ""
    while True:
        prefix = base
        while len((prefix + suffix).encode("utf-8")) > MAX_NAME_BYTES:
            prefix = prefix[:-1]
        directory = f"{parent}/{prefix}{suffix}"
        target = _safe_target(root, directory)
        occupied = await (await connection.execute(
            "SELECT 1 FROM download_group_dirs WHERE directory=?", (directory,),
        )).fetchone()
        if not occupied and not target.exists():
            try:
                target.mkdir(parents=True, exist_ok=False)
            except FileExistsError:
                suffix = f"_{message_id}" if not suffix else f"_{message_id}_{uuid.uuid4().hex[:8]}"
                continue
            await connection.execute(
                "INSERT INTO download_group_dirs(owner_user_id,chat_id,group_key,directory) VALUES (?,?,?,?)",
                (owner_id, chat_id, group_key, directory),
            )
            return directory
        suffix = f"_{message_id}" if not suffix else f"_{message_id}_{uuid.uuid4().hex[:8]}"


def _row_to_subscription(row) -> dict[str, Any]:
    values = dict(zip(SUBSCRIPTION_KEYS, row))
    values["options"] = json.loads(values["options"] or "{}")
    for key in ("enabled", "deleted", "history_done"):
        values[key] = bool(values[key])
    return values


def _row_to_task(row) -> dict[str, Any]:
    task = dict(zip(TASK_KEYS, row))
    if not task.get("group_key"):
        task["group_key"] = task_group_key(task["chat_id"], task["message_id"])
    if not task.get("group_published_at"):
        task["group_published_at"] = float(task.get("published_at") or 0)
    return task


def format_published_time(timestamp: float) -> str:
    if not timestamp:
        return "—"
    return datetime.fromtimestamp(float(timestamp)).strftime("%Y-%m-%d %H:%M:%S")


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
                mgid = str(task.get("media_group_id") or "")
                if mgid and task.get("group_key"):
                    await connection.execute(
                        "UPDATE download_tasks SET media_group_id=?, group_key=?, "
                        "group_published_at=COALESCE(NULLIF(?,0),group_published_at) WHERE id=?",
                        (mgid, str(task["group_key"]), float(task.get("group_published_at") or 0), int(existing[0])),
                    )
                continue
            assigned_path = str(task["file_path"])
            group_key = str(task.get("group_key") or "") or task_group_key(
                int(task["chat_id"]), int(task["message_id"]), task.get("media_group_id")
            )
            group_published_at = float(task.get("group_published_at") or task.get("published_at") or time.time())
            task = {**task, "group_key": group_key}
            group_checked = 1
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
                "file_unique_id, file_name, file_path, caption_text, size_bytes, priority, status, error, published_at, layout_version, "
                "group_key, group_published_at, group_checked, media_group_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
                (
                    int(subscription_id), int(task["owner_user_id"]), int(task["chat_id"]),
                    int(task["message_id"]), int(task.get("media_index", 0)), str(task["media_type"]),
                    str(task.get("file_unique_id") or ""), Path(assigned_path).name, assigned_path,
                    str(task.get("caption_text") or ""), int(task.get("size_bytes") or 0),
                    1 if task.get("live") else 0, str(task.get("status") or "pending"),
                    str(task.get("error") or ""),
                    float(task.get("published_at") or time.time()),
                    group_key,
                    group_published_at,
                    group_checked,
                    str(task.get("media_group_id") or ""),
                ),
            )
            await connection.execute(
                "UPDATE download_tasks SET group_key=COALESCE(NULLIF(group_key,''),?), "
                "group_published_at=CASE WHEN group_published_at=0 THEN ? ELSE group_published_at END "
                "WHERE owner_user_id=? AND chat_id=? AND message_id=? AND media_index=?",
                (group_key, group_published_at, int(task["owner_user_id"]), int(task["chat_id"]),
                 int(task["message_id"]), int(task.get("media_index", 0))),
            )

    await _run_in_db(action, commit=True)


async def update_download_task_group(
    task_id: int,
    *,
    owner_user_id: int,
    group_key: str,
    group_published_at: float,
    file_path: str,
    caption_text: str | None = None,
) -> None:
    assignments = "group_key=?, group_published_at=?, file_path=?, file_name=?"
    values: list[Any] = [
        group_key, float(group_published_at), str(file_path), Path(file_path).name,
    ]
    if caption_text is not None:
        assignments += ", caption_text=?"
        values.append(str(caption_text))
    values.extend((int(task_id), int(owner_user_id)))
    await _execute(
        f"UPDATE download_tasks SET {assignments} WHERE id=? AND owner_user_id=?",
        tuple(values), commit=True,
    )


async def claim_download_task(owner_user_id: int, *, require_prepared: bool = False) -> dict[str, Any] | None:
    async def action(connection):
        if require_prepared:
            unprepared = await (await connection.execute(
                "SELECT 1 FROM download_tasks WHERE owner_user_id=? AND (layout_version=0 OR (group_key LIKE 'm:%' AND media_group_id<>'')) "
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
    q: str = "",
    date_from_ts: float | None = None,
    date_to_ts: float | None = None,
) -> tuple[list[dict[str, Any]], int]:
    status_clause = {
        "queue": " AND status IN ('pending','downloading')",
        "records": " AND status = 'done'",
        "failed": " AND status = 'failed'",
    }.get(view, "")
    subscription_clause = " AND subscription_id = ?" if subscription_id is not None else ""
    parameters: list[Any] = [int(owner_user_id)]
    if subscription_id is not None:
        parameters.append(int(subscription_id))
    filter_clauses = ""
    filter_params: list[Any] = []
    keyword = str(q or "").strip()
    if keyword:
        like = f"%{keyword}%"
        filter_clauses += " AND (file_name LIKE ? OR file_path LIKE ? OR caption_text LIKE ?)"
        filter_params.extend((like, like, like))
    if date_from_ts is not None:
        filter_clauses += " AND COALESCE(NULLIF(group_published_at,0), published_at) >= ?"
        filter_params.append(float(date_from_ts))
    if date_to_ts is not None:
        filter_clauses += " AND COALESCE(NULLIF(group_published_at,0), published_at) <= ?"
        filter_params.append(float(date_to_ts))

    where_sql = f"WHERE owner_user_id = ?{status_clause}{subscription_clause}{filter_clauses}"
    all_params = [*parameters, *filter_params]
    order_sql = "ORDER BY COALESCE(NULLIF(group_published_at,0), published_at), chat_id, message_id, media_index, id"
    safe_limit = max(1, int(limit))
    safe_offset = max(0, int(offset))
    rows = await _fetchall(
        f"SELECT {TASK_COLUMNS} FROM download_tasks {where_sql} {order_sql} LIMIT ? OFFSET ?",
        tuple([*all_params, safe_limit, safe_offset]),
    )
    count_row = await _fetchone(
        f"SELECT COUNT(*) FROM download_tasks {where_sql}",
        tuple(all_params),
    )
    return [_row_to_task(row) for row in rows], int(count_row[0] if count_row else 0)


async def download_task_focus_page(
    owner_user_id: int,
    *,
    view: str,
    focus_id: int,
    subscription_id: int | None = None,
    limit: int = 30,
    q: str = "",
    date_from_ts: float | None = None,
    date_to_ts: float | None = None,
) -> tuple[int | None, list[dict[str, Any]]]:
    """返回任务所在页码，并直接返回该页的任务列表。"""
    safe_limit = max(1, int(limit))
    status_map = {
        "queue": (" AND status IN ('pending','downloading')", {"pending", "downloading"}),
        "records": (" AND status = 'done'", {"done"}),
        "failed": (" AND status = 'failed'", {"failed"}),
    }
    status_sql, allowed = status_map.get(view, ("", {"pending", "downloading", "done", "failed"}))
    target = await get_download_task(int(focus_id), owner_user_id=owner_user_id)
    if target is None or target["status"] not in allowed:
        return None, []
    sub_sql = " AND subscription_id = ?" if subscription_id is not None else ""
    base_params: list[Any] = [int(owner_user_id)]
    if subscription_id is not None:
        base_params.append(int(subscription_id))
        if int(target["subscription_id"]) != int(subscription_id):
            return None, []
    filter_sql = ""
    filter_params: list[Any] = []
    keyword = str(q or "").strip()
    if keyword:
        like = f"%{keyword}%"
        filter_sql += " AND (file_name LIKE ? OR file_path LIKE ? OR caption_text LIKE ?)"
        filter_params.extend((like, like, like))
    if date_from_ts is not None:
        filter_sql += " AND COALESCE(NULLIF(group_published_at,0), published_at) >= ?"
        filter_params.append(float(date_from_ts))
    if date_to_ts is not None:
        filter_sql += " AND COALESCE(NULLIF(group_published_at,0), published_at) <= ?"
        filter_params.append(float(date_to_ts))

    where_sql = f"WHERE owner_user_id = ?{status_sql}{sub_sql}{filter_sql}"
    params = [*base_params, *filter_params]
    expr = "COALESCE(NULLIF(group_published_at,0), published_at)"
    tts = float(target.get("group_published_at") or target.get("published_at") or 0)
    row = await _fetchone(
        f"SELECT COUNT(*) FROM download_tasks {where_sql} AND ("
        f"{expr} < ? OR ({expr} = ? AND (chat_id < ? OR (chat_id = ? AND (message_id < ? OR ("
        f"message_id = ? AND (media_index < ? OR (media_index = ? AND id < ?))))))))",
        tuple([
            *params, tts, tts, int(target["chat_id"]), int(target["chat_id"]),
            int(target["message_id"]), int(target["message_id"]),
            int(target["media_index"]), int(target["media_index"]), int(target["id"]),
        ]),
    )
    position = int(row[0]) if row else None
    if position is None:
        return None, []
    page_no = (position // safe_limit) + 1
    rows = await _fetchall(
        f"SELECT {TASK_COLUMNS} FROM download_tasks {where_sql} "
        f"ORDER BY {expr}, chat_id, message_id, media_index, id LIMIT ? OFFSET ?",
        tuple([*params, safe_limit, (page_no - 1) * safe_limit]),
    )
    return page_no, [_row_to_task(r) for r in rows]


async def download_task_position(
    owner_user_id: int, view: str, focus_id: int, subscription_id: int | None, all_params: list[Any]
) -> int | None:
    target = await get_download_task(int(focus_id), owner_user_id=owner_user_id)
    if target is None:
        return None
    allowed = {
        "queue": {"pending", "downloading"},
        "records": {"done"},
        "failed": {"failed"},
    }.get(view, {"pending", "downloading", "done", "failed"})
    if target["status"] not in allowed:
        return None
    if subscription_id is not None and int(target["subscription_id"]) != int(subscription_id):
        return None
    status_clause = {
        "queue": " AND status IN ('pending','downloading')",
        "records": " AND status = 'done'",
        "failed": " AND status = 'failed'",
    }.get(view, "")
    subscription_clause = " AND subscription_id = ?" if subscription_id is not None else ""
    base_where = f"WHERE owner_user_id = ?{status_clause}{subscription_clause}"
    base_params = [int(owner_user_id)]
    if subscription_id is not None:
        base_params.append(int(subscription_id))
    filter_clauses = ""
    filter_params: list[Any] = []
    for part in all_params[1 + (1 if subscription_id is not None else 0):]:
        filter_params.append(part)
    # 直接从 all_params 中提取过滤子句对应的参数长度（关键字 3 个、起止日期各 1 个）
    expected = 0
    tail = all_params[len(base_params):]
    index = 0
    if index < len(tail) and len(tail) >= 3 and tail[index] == tail[index + 2]:
        filter_clauses += " AND (file_name LIKE ? OR file_path LIKE ? OR caption_text LIKE ?)"
        filter_params.extend(tail[:3])
        index += 3
    if index < len(tail) and len(tail) - index in (1, 2):
        filter_clauses += " AND COALESCE(NULLIF(group_published_at,0), published_at) >= ?"
        filter_params.append(tail[index])
        index += 1
    if index < len(tail):
        filter_clauses += " AND COALESCE(NULLIF(group_published_at,0), published_at) <= ?"
        filter_params.append(tail[index])

    tts = float(target.get("group_published_at") or target.get("published_at") or 0)
    expr = "COALESCE(NULLIF(group_published_at,0), published_at)"
    row = await _fetchone(
        f"SELECT COUNT(*) FROM download_tasks {base_where}{filter_clauses} AND ("
        f"{expr} < ? OR ({expr} = ? AND (chat_id < ? OR (chat_id = ? AND (message_id < ? OR ("
        f"message_id = ? AND (media_index < ? OR (media_index = ? AND id < ?))))))))",
        tuple([
            *base_params, *filter_params, tts, tts, int(target["chat_id"]), int(target["chat_id"]),
            int(target["message_id"]), int(target["message_id"]),
            int(target["media_index"]), int(target["media_index"]), int(target["id"]),
        ]),
    )
    return int(row[0]) if row else None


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
    task_id: int, attempts: int, error: str = "", *, retry_at: float = 0, refund_attempt: bool = False
) -> bool:
    return await _update_running_task(
        task_id,
        attempts,
        "status = 'pending', error = ?, retry_at = ?, attempts = MAX(0, attempts - ?), updated_at = CURRENT_TIMESTAMP",
        (str(error or "")[:2000], float(retry_at), int(refund_attempt)),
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
