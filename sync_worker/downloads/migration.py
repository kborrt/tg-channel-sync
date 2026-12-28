from __future__ import annotations

import asyncio
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import database as db
from pyrogram.errors import FloodPremiumWait, FloodWait
from storage.downloads import resolve_message_directory, task_group_key
from sync_worker.downloads.files import _caption_path, _safe_target, ensure_download_dir, _file_hash, _write_caption
from sync_worker.downloads.source import _caption_text as make_caption, _message_date, message_folder, folder_from_body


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
        "SELECT 1 FROM download_tasks WHERE owner_user_id=? "
        "AND (layout_version=0 OR (group_key LIKE 'm:%' AND media_group_id<>'')) LIMIT 1",
        (owner,),
    )
    return row is not None


async def _fetch_message_safe(client, chat_id: int, message_id: int):
    while True:
        try:
            msg = await client.get_messages(chat_id, message_id)
            if isinstance(msg, list):
                return msg[0] if msg else None
            return msg
        except (FloodWait, FloodPremiumWait) as exc:
            seconds = max(1, int(getattr(exc, "value", 0) or 0))
            await db.add_sys_log("WARNING", f"本地下载目录迁移触发 Telegram 限速，等待 {seconds} 秒")
            await asyncio.sleep(seconds + 1)
        except Exception as exc:
            if not _is_unavailable_error(exc):
                raise
            return None


class _CaptionMsg:
    def __init__(self, body: str, timestamp: float):
        self.caption = body
        self.text = None
        self.date = datetime.fromtimestamp(timestamp, tz=timezone.utc)


def _message_body_of(message: Any) -> str:
    value = getattr(message, "caption", None) or getattr(message, "text", None)
    if value is None:
        return ""
    return str(getattr(value, "text", value) or "")


async def _resolve_group_context(client, task: dict[str, Any], album_members_cache: dict[tuple[int, str], list[Any]]) -> dict[str, Any]:
    message = await _fetch_message_safe(client, task["chat_id"], task["message_id"])
    if message is not None and not getattr(message, "empty", False) and not _is_expected_chat(message, task["chat_id"]):
        raise ValueError("迁移源消息所属会话不一致")

    members: list[Any] = []
    group_key = task_group_key(task["chat_id"], task["message_id"])
    if message is not None and not getattr(message, "empty", False):
        gid = str(getattr(message, "media_group_id", "") or "").strip()
        if gid:
            group_key = task_group_key(task["chat_id"], task["message_id"], gid)
            cache_key = (int(task["chat_id"]), gid)
            if cache_key in album_members_cache:
                members = album_members_cache[cache_key]
            else:
                members = [message]
                if hasattr(client, "get_media_group"):
                    try:
                        fetched = await client.get_media_group(task["chat_id"], int(task["message_id"]))
                        if isinstance(fetched, list) and fetched:
                            merged = {int(m.id): m for m in members}
                            for item in fetched:
                                if str(getattr(item, "media_group_id", "") or "") == gid:
                                    merged[int(item.id)] = item
                            members = [merged[k] for k in sorted(merged)]
                    except Exception:
                        pass
                album_members_cache[cache_key] = members
        else:
            members = [message]

    if group_key.startswith("g:"):
        ordered = sorted([m for m in members if getattr(m, "id", None)], key=lambda m: int(m.id))
        first_ts = _message_date(ordered[0]).timestamp() if ordered else float(
            task.get("group_published_at") or task.get("published_at") or _estimated_date(task["file_path"])
        )
        body = next((_message_body_of(m) for m in ordered if _message_body_of(m).strip()), "")
        first_msg_id = min(int(m.id) for m in members) if members else int(task["message_id"])
        return {
            "group_key": group_key,
            "timestamp": first_ts,
            "folder": folder_from_body(body, first_msg_id),
            "body": body or None,
            "estimated": False,
        }

    if message is not None and not getattr(message, "empty", False):
        return {
            "group_key": group_key,
            "timestamp": _message_date(message).timestamp(),
            "folder": message_folder(message, task["message_id"]),
            "body": _message_body_of(message),
            "estimated": False,
        }

    return {
        "group_key": group_key,
        "timestamp": _estimated_date(task["file_path"]),
        "folder": f"消息_{task['message_id']}",
        "body": None,
        "estimated": True,
    }


def _estimated_date(path: str) -> float:
    match = re.search(r"(?:^|/)(\d{4}-\d{2})(?:/|$)", path.replace("\\", "/"))
    value = datetime.strptime(match[1], "%Y-%m") if match else datetime(1970, 1, 1)
    return value.replace(tzinfo=timezone.utc).timestamp()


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


async def _legacy_dir_for_member(owner: int, chat_id: int, group_key: str, members: list[Any]) -> str | None:
    """若相册成员之前已建过目录（如带标签的文件夹），优先认领它而不是新建重复目录。"""
    for member in sorted(members, key=lambda m: int(m.id)):
        row = await db._fetchone(
            "SELECT directory FROM download_message_dirs WHERE owner_user_id=? AND chat_id=? AND message_id=?",
            (owner, chat_id, int(member.id)),
        )
        if row:
            candidate = row[0]
            # 若另一个相册组已经占用了该目录，则不复用
            claimed = await db._fetchone(
                "SELECT group_key FROM download_group_dirs WHERE owner_user_id=? AND chat_id=? AND directory=?",
                (owner, chat_id, candidate),
            )
            if claimed and claimed[0] != group_key:
                continue
            return candidate
    return None


async def migrate_owner(client, owner: int) -> None:
    raw_rows = await db._fetchall(
        "SELECT id, layout_version, group_key, group_checked, media_group_id FROM download_tasks WHERE owner_user_id=? "
        "ORDER BY chat_id, message_id, media_index, id",
        (owner,),
    )
    root = ensure_download_dir()
    settings = await db.get_download_settings()
    await db.requeue_all_downloading_tasks()

    all_tasks = []
    for row in raw_rows:
        t = await db.get_download_task(row[0], owner_user_id=owner)
        if t is not None:
            t["_raw_group_key"] = row[2] or ""
            t["_raw_checked"] = int(row[3] or 0)
            t["_raw_mgid"] = row[4] or ""
            all_tasks.append(t)

    # 按会话分组处理，同一相册的成员先一起解析，保证目录名取自首个带文字成员
    by_chat: dict[int, list[dict[str, Any]]] = {}
    for task in all_tasks:
        by_chat.setdefault(int(task["chat_id"]), []).append(task)

    touched_dirs: set[Path] = set()
    album_members_cache: dict[tuple[int, str], list[Any]] = {}

    for chat_id, chat_tasks in by_chat.items():
        # 1) 找出仍需核实归属的任务并查询各自 Telegram 归属，得到确定的 group_key
        resolved: dict[int, dict[str, Any]] = {}
        for task in chat_tasks:
            # group_checked=0 表示尚未核实 Telegram 媒体组归属（含升级前的旧数据）；已核实但 media_group_id 与 group_key 不一致时也重核
            need = task["layout_version"] == 0 or not task["_raw_checked"] or not task["_raw_group_key"]
            if task["_raw_group_key"].startswith("m:") and task["_raw_mgid"]:
                # 重扫已提供明确的 media_group_id，无需再向 Telegram 拉消息核实归属
                fallback_ts = float(task.get("group_published_at") or task.get("published_at") or _estimated_date(task["file_path"]))
                resolved[task["id"]] = {
                    "group_key": f"g:{task['_raw_mgid']}", "timestamp": fallback_ts,
                    "media_group_id": task["_raw_mgid"], "body": None, "folder": None,
                }
                need = False
            if need:
                if shutil.disk_usage(root).free < float(settings["min_free_gb"]) * 1024 ** 3:
                    raise OSError("目录迁移暂停：磁盘剩余空间不足")
                ctx = await _resolve_group_context(client, task, album_members_cache)
                ctx["media_group_id"] = ctx["group_key"][2:] if ctx["group_key"].startswith("g:") else ""
                resolved[task["id"]] = ctx
            else:
                gkey = task["_raw_group_key"]
                fallback_ts = float(task.get("group_published_at") or task.get("published_at") or _estimated_date(task["file_path"]))
                resolved[task["id"]] = {
                    "group_key": gkey, "cached_only": True, "media_group_id": task["_raw_mgid"],
                    "timestamp": fallback_ts,
                }

        # 2) 对确定 group_key 的所有任务（包括已分组但本次新加入的），按相册组一起处理
        groups: dict[str, list[dict[str, Any]]] = {}
        for task in chat_tasks:
            gkey = resolved[task["id"]]["group_key"]
            # 只处理本次需要迁移/归组的任务；已就绪且已持久化目录的 g: 任务跳过
            ctx = resolved[task["id"]]
            if ctx.get("cached_only"):
                cached = await db._fetchone(
                    "SELECT directory FROM download_group_dirs WHERE owner_user_id=? AND chat_id=? AND group_key=?",
                    (owner, chat_id, gkey),
                )
                if cached:
                    continue
            groups.setdefault(gkey, []).append(task)

        for group_key, group_tasks in groups.items():
            # 为该相册组计算统一的目录名和首条时间
            group_ts = None
            shared_body = None
            folder = None
            estimated_any = False
            member_objs: list[Any] = []
            if group_key.startswith("g:"):
                gid = group_key[2:]
                member_objs = album_members_cache.get((chat_id, gid), [])
            for task in group_tasks:
                ctx = resolved[task["id"]]
                if ctx.get("estimated"):
                    estimated_any = True
                if ctx.get("timestamp") is not None and (group_ts is None or ctx["timestamp"] < group_ts):
                    group_ts = ctx["timestamp"]
                if ctx.get("body") and not shared_body:
                    shared_body = ctx["body"]
                    folder = ctx["folder"]
            if group_key.startswith("g:") and member_objs:
                ordered = sorted([m for m in member_objs if getattr(m, "id", None)], key=lambda m: int(m.id))
                if ordered:
                    group_ts = _message_date(ordered[0]).timestamp()
                first_msg_id = min(int(m.id) for m in member_objs) if member_objs else min(int(t["message_id"]) for t in group_tasks)
                body_from_members = next((_message_body_of(m) for m in ordered if _message_body_of(m).strip()), "")
                folder = folder_from_body(body_from_members or shared_body or "", first_msg_id)
                shared_body = body_from_members or shared_body
            else:
                folder = folder or f"消息_{min(int(t['message_id']) for t in group_tasks)}"
            note_group = "源消息不可用，发布时间为估算值" if estimated_any and group_ts else ""

            legacy_dir = await _legacy_dir_for_member(owner, chat_id, group_key, member_objs) if group_key.startswith("g:") else None
            if not legacy_dir and group_tasks and group_key.startswith("m:"):
                # 单条消息：沿用其自身已有的目录映射
                legacy_row = await db._fetchone(
                    "SELECT directory FROM download_message_dirs WHERE owner_user_id=? AND chat_id=? AND message_id=?",
                    (owner, chat_id, int(group_tasks[0]["message_id"])),
                )
                if legacy_row:
                    legacy_dir = legacy_row[0]

            subscription_folder = Path(group_tasks[0]["file_path"]).parts[0]
            month = datetime.fromtimestamp(group_ts).astimezone().strftime("%Y-%m")
            candidate = {
                **group_tasks[0],
                "group_key": group_key,
                "legacy_directory": legacy_dir,
                "message_folder": folder or f"消息_{group_tasks[0]['message_id']}",
                "file_path": f"{subscription_folder}/{month}/x",
            }

            async def prepare_dir(connection):
                return await resolve_message_directory(connection, candidate)

            directory = await db._run_in_db(prepare_dir, commit=True)
            old_media_paths = {
                os.path.normcase(str(_safe_target(root, t["file_path"]))) for t in group_tasks
            }

            for task in group_tasks:
                original_name = Path(task["file_path"]).name
                candidate_path = f"{directory}/{original_name}"

                async def prepare_file(connection):
                    final_path = candidate_path
                    sequence = 0
                    while True:
                        resolved_old = _safe_target(root, task["file_path"])
                        target = _safe_target(root, final_path)
                        occupied = await (await connection.execute(
                            "SELECT 1 FROM download_tasks WHERE file_path=? AND id<>?", (final_path, task["id"]),
                        )).fetchone()
                        is_same_location = resolved_old.resolve() == target.resolve()
                        moved_here_already = target.is_file() and not resolved_old.exists()
                        if not occupied and (is_same_location or not target.exists() or moved_here_already):
                            break
                        sequence += 1
                        orig = Path(original_name)
                        final_path = f"{directory}/{orig.stem}-{sequence}{orig.suffix}"
                    return final_path

                final_path = await db._run_in_db(prepare_file, commit=True)
                old = _safe_target(root, task["file_path"])
                new = _safe_target(root, final_path)
                if old.parent != new.parent:
                    touched_dirs.add(old.parent)
                new.parent.mkdir(parents=True, exist_ok=True)
                old_part = old.with_name(f".{task['id']}_{old.name}.part")
                new_part = new.with_name(f".{task['id']}_{new.name}.part")
                found = await asyncio.to_thread(_move_file, old, new)
                part_found = await asyncio.to_thread(_move_file, old_part, new_part)
                old_caption = _caption_path(old)
                new_caption = _caption_path(new)
                if os.path.normcase(str(old_caption)) not in old_media_paths:
                    await asyncio.to_thread(_move_file, old_caption, new_caption)

                ctx = resolved[task["id"]]
                note = note_group if not ctx.get("cached_only") else ""
                caption_text = task["caption_text"]
                if shared_body and str(shared_body).strip() and not caption_text:
                    sub = await db.get_download_subscription(task["subscription_id"])
                    if sub and (sub.get("options") or {}).get("save_caption", True):
                        caption_text = make_caption(sub, _CaptionMsg(shared_body, group_ts), int(task["message_id"]))
                if caption_text and caption_text != task["caption_text"] and not _caption_path(new).exists():
                    await _write_caption(new, caption_text)

                if task["status"] == "done" and not found:
                    note = "; ".join(filter(None, [note, "原文件缺失，保留已完成去重记录"]))
                reset = task["status"] != "done" and not part_found and not found
                was_downloading = task["status"] == "downloading"
                merged_error = note if note else ("" if task["layout_version"] == 0 else task["error"])

                async def finish(connection):
                    await connection.execute(
                        "UPDATE download_tasks SET file_path=?,file_name=?,published_at=?,group_published_at=?,group_key=?,"
                        "media_group_id=?,layout_version=1,group_checked=1,caption_text=?,error=?,"
                        "downloaded_bytes=CASE WHEN ? THEN 0 ELSE downloaded_bytes END,"
                        "publish_hash=CASE WHEN ? THEN '' ELSE publish_hash END,"
                        "status=CASE WHEN ? THEN 'pending' ELSE status END,"
                        "retry_at=CASE WHEN ? THEN 0 ELSE retry_at END WHERE id=? AND owner_user_id=?",
                        (final_path, new.name, group_ts, group_ts, group_key, ctx.get("media_group_id", group_key[2:] if group_key.startswith("g:") else ""),
                         caption_text, merged_error,
                         reset, reset, was_downloading, was_downloading, task["id"], owner),
                    )

                await db._run_in_db(finish, commit=True)

    for directory in sorted(touched_dirs, key=lambda p: len(p.parts), reverse=True):
        try:
            if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
                if directory.parent.is_dir() and re.fullmatch(r"\d{4}-\d{2}", directory.parent.name):
                    directory.rmdir()
        except OSError:
            pass
