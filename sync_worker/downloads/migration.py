from __future__ import annotations

import asyncio
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import database as db
from pyrogram.errors import FloodPremiumWait, FloodWait
from storage.downloads import resolve_message_directory
from sync_worker.downloads.files import _caption_path, _safe_target, ensure_download_dir, _file_hash
from sync_worker.downloads.source import _message_date, message_folder


UNAVAILABLE_ERROR_NAMES = {
    "ChannelPrivate", "PeerIdInvalid", "MessageIdInvalid", "MessageIdsEmpty",
    "ChatIdInvalid", "ChannelInvalid", "ChatInvalid",
}
UNAVAILABLE_RPC_CODES = {
    "CHANNEL_PRIVATE", "PEER_ID_INVALID", "MESSAGE_ID_INVALID", "MESSAGE_IDS_EMPTY",
    "CHAT_ID_INVALID", "CHANNEL_INVALID", "CHAT_INVALID",
}


def _is_unavailable_error(exc: Exception) -> bool:
    code = str(getattr(exc, "MESSAGE", "") or getattr(exc, "code", "") or "")
    return type(exc).__name__ in UNAVAILABLE_ERROR_NAMES or code in UNAVAILABLE_RPC_CODES


def _is_expected_chat(message, chat_id: int) -> bool:
    peer_id = getattr(getattr(message, "chat", None), "id", None)
    return peer_id is not None and int(peer_id) == int(chat_id)


async def needs_migration(owner: int) -> bool:
    row = await db._fetchone(
        "SELECT 1 FROM download_tasks WHERE owner_user_id=? AND layout_version=0 LIMIT 1", (owner,),
    )
    return row is not None


def _estimated_date(path: str) -> float:
    match = re.search(r"(?:^|/)(\d{4}-\d{2})(?:/|$)", path.replace("\\", "/"))
    value = datetime.strptime(match[1], "%Y-%m") if match else datetime(1970, 1, 1)
    return value.replace(tzinfo=timezone.utc).timestamp()


def new_caption_name(filename: str) -> str:
    return Path(_caption_path(Path(filename))).name


def _move_file(old: Path, new: Path) -> bool:
    if old.is_symlink() or new.is_symlink():
        raise ValueError("迁移路径不能包含符号链接")
    if os.path.normcase(os.path.abspath(old)) == os.path.normcase(os.path.abspath(new)):
        return old.is_file()
    if not old.exists():
        return new.is_file()
    if new.exists():
        if not new.is_file() or old.stat().st_size != new.stat().st_size or _file_hash(old) != _file_hash(new):
            raise FileExistsError(f"迁移目标已存在: {new.name}")
    else:
        os.rename(old, new)
        return True
    old.unlink()
    return True


async def migrate_owner(client, owner: int) -> None:
    rows = await db._fetchall(
        "SELECT id FROM download_tasks WHERE owner_user_id=? AND layout_version=0 ORDER BY chat_id,message_id,media_index,id",
        (owner,),
    )
    root = ensure_download_dir()
    settings = await db.get_download_settings()
    if shutil.disk_usage(root).free < float(settings["min_free_gb"]) * 1024 ** 3:
        raise OSError("目录迁移暂停：磁盘剩余空间不足")
    await db.requeue_all_downloading_tasks()
    moved_captions: set[str] = set()
    old_media_paths = set()
    for item in rows:
        row_task = await db.get_download_task(item[0], owner_user_id=owner)
        if row_task is not None:
            old_media_paths.add(os.path.normcase(str(_safe_target(root, row_task["file_path"]))))
    for row in rows:
        task = await db.get_download_task(row[0], owner_user_id=owner)
        if task is None or task["layout_version"] != 0:
            continue
        journal = await db._fetchone(
            "SELECT old_path,new_path,published_at,note FROM download_migrations WHERE task_id=?", (task["id"],),
        )
        if journal is None:
            note = ""
            while True:
                try:
                    message = await client.get_messages(task["chat_id"], task["message_id"])
                    if isinstance(message, list):
                        message = message[0] if message else None
                    break
                except (FloodWait, FloodPremiumWait) as exc:
                    seconds = max(1, int(getattr(exc, "value", 0) or 0))
                    await db.add_sys_log("WARNING", f"本地下载目录迁移触发 Telegram 限速，等待 {seconds} 秒")
                    await asyncio.sleep(seconds + 1)
                except Exception as exc:
                    if not _is_unavailable_error(exc):
                        raise
                    message = None
                    break
            if message and not getattr(message, "empty", False):
                if not _is_expected_chat(message, task["chat_id"]):
                    raise ValueError("迁移源消息所属会话不一致")
                timestamp = _message_date(message).timestamp()
                folder = message_folder(message, task["message_id"])
            else:
                timestamp = _estimated_date(task["file_path"])
                folder = f"消息_{task['message_id']}"
                note = "源消息不可用，发布时间为估算值"
            original_parent = Path(task["file_path"]).parent
            subscription_folder = original_parent.parts[0]
            month = datetime.fromtimestamp(timestamp).astimezone().strftime("%Y-%m")
            candidate = {**task, "message_folder": folder, "file_path": f"{subscription_folder}/{month}/{Path(task['file_path']).name}"}

            async def prepare(connection):
                directory = await resolve_message_directory(connection, candidate)
                new_path = f"{directory}/{Path(task['file_path']).name}"
                sequence = 0
                while True:
                    resolved_old = _safe_target(root, task["file_path"])
                    target = _safe_target(root, new_path)
                    caption_rel = Path(directory) / new_caption_name(new_path)
                    occupied = await (await connection.execute(
                        "SELECT 1 FROM download_tasks WHERE file_path=? AND id<>? UNION ALL "
                        "SELECT 1 FROM download_migrations WHERE new_path=? AND task_id<>?",
                        (new_path, task["id"], new_path, task["id"]),
                    )).fetchone()
                    caption_occupied = await (await connection.execute(
                        "SELECT 1 FROM download_tasks WHERE file_path=? AND id<>? UNION ALL "
                        "SELECT 1 FROM download_migrations WHERE new_path=? AND task_id<>?",
                        (caption_rel.as_posix(), task["id"], caption_rel.as_posix(), task["id"]),
                    )).fetchone()
                    is_same_location = resolved_old.resolve() == target.resolve()
                    if not occupied and not caption_occupied and (is_same_location or not target.exists()):
                        break
                    sequence += 1
                    original = Path(candidate["file_path"])
                    new_path = f"{directory}/{original.stem}-{sequence}{original.suffix}"
                await connection.execute(
                    "INSERT INTO download_migrations(task_id,old_path,new_path,published_at,note) VALUES (?,?,?,?,?)",
                    (task["id"], task["file_path"], new_path, timestamp, note),
                )
                return (task["file_path"], new_path, timestamp, note)

            journal = await db._run_in_db(prepare, commit=True)
        old_path, new_path, timestamp, note = journal
        old = _safe_target(root, old_path)
        new = _safe_target(root, new_path)
        new.parent.mkdir(parents=True, exist_ok=True)
        old_part = old.with_name(f".{task['id']}_{old.name}.part")
        new_part = new.with_name(f".{task['id']}_{new.name}.part")
        found = await asyncio.to_thread(_move_file, old, new)
        await asyncio.to_thread(_move_file, _caption_path(old), _caption_path(new))
        part_found = await asyncio.to_thread(_move_file, old_part, new_part)
        old_caption = _caption_path(old)
        new_caption = _caption_path(new)
        caption_key = f"{old_caption}->{new_caption}"
        if caption_key not in moved_captions:
            moved_captions.add(caption_key)
            if os.path.normcase(str(old_caption)) not in old_media_paths:
                await asyncio.to_thread(_move_file, old_caption, new_caption)
        if task["status"] == "done" and not found:
            note = "; ".join(filter(None, [note, "原文件缺失，保留已完成去重记录"]))
        reset = task["status"] != "done" and not part_found and not found
        was_downloading = task["status"] == "downloading"

        async def finish(connection):
            await connection.execute(
                "UPDATE download_tasks SET file_path=?,file_name=?,published_at=?,layout_version=1,error=?, "
                "downloaded_bytes=CASE WHEN ? THEN 0 ELSE downloaded_bytes END, "
                "publish_hash=CASE WHEN ? THEN '' ELSE publish_hash END, "
                "status=CASE WHEN ? THEN 'pending' ELSE status END, "
                "retry_at=CASE WHEN ? THEN 0 ELSE retry_at END WHERE id=? AND owner_user_id=?",
                (new_path, new.name, timestamp, note, reset, reset, was_downloading, was_downloading, task["id"], owner),
            )
            await connection.execute("UPDATE download_migrations SET state='done',note=? WHERE task_id=?", (note, task["id"]))

        await db._run_in_db(finish, commit=True)
        if note:
            await db.add_sys_log("WARNING", f"本地下载迁移消息 {task['message_id']}: {note}")
