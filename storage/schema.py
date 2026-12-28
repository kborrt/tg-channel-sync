"""建表、兼容迁移及默认值初始化；SQL 和迁移顺序保持集中可查。"""
from __future__ import annotations
import logging
import sqlite3
from contextlib import closing
import aiosqlite
from app_paths import pyrogram_user_session_base
from storage import state
from storage.connection import (
    _run_in_db,
)


async def _migrate_channel_mappings(conn: aiosqlite.Connection) -> None:
    old_channel_rows = []
    old_channel_sql_row = await (
        await conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'channel_mappings'"
        )
    ).fetchone()
    if old_channel_sql_row and "source_id INTEGER NOT NULL UNIQUE" in (old_channel_sql_row[0] or ""):
        old_channel_rows = await (await conn.execute("SELECT source_id, target_id FROM channel_mappings")).fetchall()
        await conn.execute("ALTER TABLE channel_mappings RENAME TO channel_mappings_old")

    await conn.execute(
        "CREATE TABLE IF NOT EXISTS channel_mappings ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "source_id INTEGER NOT NULL, "
        "target_id INTEGER NOT NULL, "
        "UNIQUE(source_id, target_id))"
    )
    if old_channel_rows:
        await conn.executemany(
            "INSERT OR IGNORE INTO channel_mappings (source_id, target_id) VALUES (?, ?)",
            old_channel_rows,
        )
        await conn.execute("DROP TABLE channel_mappings_old")
    for column_name, column_sql in (
        ("realtime_sender", "ALTER TABLE channel_mappings ADD COLUMN realtime_sender TEXT NOT NULL DEFAULT 'bot'"),
        (
            "realtime_fallback_to_user",
            "ALTER TABLE channel_mappings ADD COLUMN realtime_fallback_to_user INTEGER NOT NULL DEFAULT 1",
        ),
        (
            "realtime_hash_perturb",
            "ALTER TABLE channel_mappings ADD COLUMN realtime_hash_perturb INTEGER NOT NULL DEFAULT 0",
        ),
        ("source_mode", "ALTER TABLE channel_mappings ADD COLUMN source_mode TEXT NOT NULL DEFAULT 'bot'"),
        ("source_ref", "ALTER TABLE channel_mappings ADD COLUMN source_ref TEXT NOT NULL DEFAULT ''"),
        (
            "last_polled_message_id",
            "ALTER TABLE channel_mappings ADD COLUMN last_polled_message_id INTEGER NOT NULL DEFAULT 0",
        ),
        # 目标类型判别列："channel"(默认/既有，普通频道/群组) | "saved"(收藏夹/Saved Messages)。
        # saved 目标在 target_id 中存 SAVED_MESSAGES_TARGET_ID(-1) 占位值，避免存真实 own id 产生 stale-id。
        ("target_type", "ALTER TABLE channel_mappings ADD COLUMN target_type TEXT NOT NULL DEFAULT 'channel'"),
        ("dialog_owner", "ALTER TABLE channel_mappings ADD COLUMN dialog_owner INTEGER NOT NULL DEFAULT 0"),
        ("enabled", "ALTER TABLE channel_mappings ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1"),
        ("source_title", "ALTER TABLE channel_mappings ADD COLUMN source_title TEXT NOT NULL DEFAULT ''"),
        ("target_title", "ALTER TABLE channel_mappings ADD COLUMN target_title TEXT NOT NULL DEFAULT ''"),
    ):
        try:
            await conn.execute(column_sql)
        except Exception:
            pass


async def _migrate_message_mappings(conn: aiosqlite.Connection) -> None:
    current_channel_rows = await (await conn.execute("SELECT source_id, target_id FROM channel_mappings")).fetchall()
    old_channel_map = {row[0]: row[1] for row in current_channel_rows}
    old_message_rows = []
    old_message_sql_row = await (
        await conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'message_mappings'"
        )
    ).fetchone()
    if old_message_sql_row and "target_channel_id" not in (old_message_sql_row[0] or ""):
        old_message_rows = await (
            await conn.execute("SELECT source_channel_id, source_msg_id, target_msg_id FROM message_mappings")
        ).fetchall()
        await conn.execute("ALTER TABLE message_mappings RENAME TO message_mappings_old")

    await conn.execute(
        "CREATE TABLE IF NOT EXISTS message_mappings ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "source_channel_id INTEGER NOT NULL, "
        "source_msg_id INTEGER NOT NULL, "
        "target_channel_id INTEGER NOT NULL, "
        "target_msg_id INTEGER NOT NULL, "
        "UNIQUE(source_channel_id, source_msg_id, target_channel_id))"
    )
    columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(message_mappings)")).fetchall()}
    if "sender_identity" not in columns:
        # 旧记录保留 NULL；不能从当前映射配置反推历史发送账号。
        await conn.execute("ALTER TABLE message_mappings ADD COLUMN sender_identity TEXT")
    if old_message_rows:
        migrated_rows = [
            (source_channel_id, source_msg_id, old_channel_map[source_channel_id], target_msg_id)
            for source_channel_id, source_msg_id, target_msg_id in old_message_rows
            if source_channel_id in old_channel_map
        ]
        if migrated_rows:
            await conn.executemany(
                "INSERT OR IGNORE INTO message_mappings "
                "(source_channel_id, source_msg_id, target_channel_id, target_msg_id) VALUES (?, ?, ?, ?)",
                migrated_rows,
            )
        await conn.execute("DROP TABLE message_mappings_old")


async def _ensure_supporting_tables(conn: aiosqlite.Connection) -> None:
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS dialog_message_mappings ("
        "owner_user_id INTEGER NOT NULL, source_channel_id INTEGER NOT NULL, source_msg_id INTEGER NOT NULL, "
        "target_channel_id INTEGER NOT NULL, target_msg_id INTEGER NOT NULL, "
        "PRIMARY KEY(owner_user_id, source_channel_id, source_msg_id, target_channel_id))"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS dialog_outputs ON dialog_message_mappings "
        "(owner_user_id, target_channel_id, target_msg_id)"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS saved_message_mappings ("
        "owner_user_id INTEGER NOT NULL CHECK(owner_user_id > 0), "
        "source_channel_id INTEGER NOT NULL, source_msg_id INTEGER NOT NULL, "
        "target_msg_id INTEGER NOT NULL, "
        "PRIMARY KEY(owner_user_id, source_channel_id, source_msg_id))"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS saved_outputs ON saved_message_mappings (owner_user_id, target_msg_id)"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS saved_poll_positions ("
        "owner_user_id INTEGER NOT NULL CHECK(owner_user_id > 0), "
        "source_id INTEGER NOT NULL, source_ref TEXT NOT NULL, "
        "last_polled_message_id INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY(owner_user_id, source_id, source_ref))"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS message_sync_receipts ("
        "source_channel_id INTEGER NOT NULL, "
        "source_msg_id INTEGER NOT NULL, "
        "target_channel_id INTEGER NOT NULL, "
        "owner_user_id INTEGER NOT NULL DEFAULT 0, "
        "status TEXT NOT NULL CHECK(status IN ('sending', 'unconfirmed')), "
        "reason TEXT NOT NULL DEFAULT '', "
        "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY(source_channel_id, source_msg_id, target_channel_id, owner_user_id))"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS history_failures ("
        "source_channel_id INTEGER NOT NULL, target_channel_id INTEGER NOT NULL, owner_user_id INTEGER NOT NULL, "
        "source_msg_id INTEGER NOT NULL, mode TEXT NOT NULL, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY(source_channel_id,target_channel_id,owner_user_id,source_msg_id))"
    )
    failure_columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(history_failures)")).fetchall()}
    for name in ("reason", "params"):
        if name not in failure_columns:
            await conn.execute(f"ALTER TABLE history_failures ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS system_logs ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "level TEXT NOT NULL, "
        "message TEXT NOT NULL, "
        "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS filter_rules ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "rule_type TEXT NOT NULL, "
        "pattern TEXT NOT NULL, "
        "replacement TEXT, "
        "is_case_sensitive INTEGER DEFAULT 0)"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS message_logs ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "action TEXT NOT NULL, "
        "detail TEXT NOT NULL, "
        "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS global_settings ("
        "setting_key TEXT PRIMARY KEY, "
        "setting_value TEXT NOT NULL)"
    )
    try:
        await conn.execute("ALTER TABLE filter_rules ADD COLUMN is_case_sensitive INTEGER DEFAULT 0")
    except Exception:
        pass
    columns = {row[1] for row in await (await conn.execute('PRAGMA table_info(filter_rules)')).fetchall()}
    if 'enabled' not in columns:
        await conn.execute('ALTER TABLE filter_rules ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1')
    if 'position' not in columns:
        await conn.execute('ALTER TABLE filter_rules ADD COLUMN position INTEGER NOT NULL DEFAULT 0')
        await conn.execute('UPDATE filter_rules SET position = id')
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_channel_source ON channel_mappings(source_id)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_channel_target ON channel_mappings(target_id)")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_source_msg_target "
        "ON message_mappings(source_channel_id, source_msg_id, target_channel_id)"
    )


async def _ensure_download_tables(conn: aiosqlite.Connection) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS download_subscriptions (
            id INTEGER PRIMARY KEY, owner_user_id INTEGER NOT NULL CHECK(owner_user_id > 0),
            chat_id INTEGER NOT NULL, title TEXT NOT NULL, username TEXT NOT NULL,
            options TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, deleted INTEGER NOT NULL DEFAULT 0,
            history_cursor INTEGER NOT NULL, history_done INTEGER NOT NULL,
            live_cursor INTEGER NOT NULL, error TEXT NOT NULL DEFAULT '',
            UNIQUE(owner_user_id, chat_id)
        )
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS download_tasks (
            id INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL REFERENCES download_subscriptions(id),
            owner_user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            media_index INTEGER NOT NULL DEFAULT 0, media_type TEXT NOT NULL, file_unique_id TEXT NOT NULL,
            file_name TEXT NOT NULL, file_path TEXT NOT NULL, caption_text TEXT NOT NULL,
            size_bytes INTEGER NOT NULL, downloaded_bytes INTEGER NOT NULL DEFAULT 0,
            publish_hash TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','downloading','done','failed')),
            attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '', updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(owner_user_id, chat_id, message_id, media_index)
        )
    """)
    columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(download_tasks)")).fetchall()}
    for name, definition in (("published_at", "REAL NOT NULL DEFAULT 0"), ("layout_version", "INTEGER NOT NULL DEFAULT 0")):
        if name not in columns:
            await conn.execute(f"ALTER TABLE download_tasks ADD COLUMN {name} {definition}")
    for name, definition in (
        ("group_key", "TEXT NOT NULL DEFAULT ''"),
        ("group_published_at", "REAL NOT NULL DEFAULT 0"),
        ("group_checked", "INTEGER NOT NULL DEFAULT 0"),
        ("media_group_id", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in columns:
            await conn.execute(f"ALTER TABLE download_tasks ADD COLUMN {name} {definition}")
    await conn.execute("CREATE TABLE IF NOT EXISTS download_group_dirs ("
                       "owner_user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, group_key TEXT NOT NULL, "
                       "directory TEXT NOT NULL, PRIMARY KEY(owner_user_id,chat_id,group_key))")
    await conn.execute("CREATE TABLE IF NOT EXISTS download_message_dirs ("
                       "owner_user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                       "directory TEXT NOT NULL UNIQUE, PRIMARY KEY(owner_user_id,chat_id,message_id))")
    dir_columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(download_message_dirs)")).fetchall()}
    if "group_key" not in dir_columns:
        await conn.execute("ALTER TABLE download_message_dirs ADD COLUMN group_key TEXT NOT NULL DEFAULT ''")
        await conn.execute("UPDATE download_message_dirs SET group_key='m:' || CAST(message_id AS TEXT) WHERE group_key=''")
    await conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS download_dir_group ON download_message_dirs "
                       "(owner_user_id, chat_id, group_key)")
    await conn.execute("CREATE TABLE IF NOT EXISTS download_migrations ("
                       "task_id INTEGER PRIMARY KEY, old_path TEXT NOT NULL, new_path TEXT NOT NULL, "
                       "published_at REAL NOT NULL, note TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'pending')")
    await conn.execute("CREATE INDEX IF NOT EXISTS download_time_order ON download_tasks "
                       "(owner_user_id,status,published_at,chat_id,message_id,media_index,id)")
    await conn.execute("CREATE INDEX IF NOT EXISTS download_queue ON download_tasks "
                       "(owner_user_id, status, priority DESC, id)")
    await conn.execute("CREATE INDEX IF NOT EXISTS download_by_subscription ON download_tasks "
                       "(subscription_id, status, id DESC)")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS download_settings (
            id INTEGER PRIMARY KEY CHECK(id = 1), concurrency INTEGER NOT NULL DEFAULT 2,
            retries INTEGER NOT NULL DEFAULT 3, min_free_gb REAL NOT NULL DEFAULT 50,
            poll_seconds INTEGER NOT NULL DEFAULT 30
        )
    """)
    await conn.execute("INSERT OR IGNORE INTO download_settings (id) VALUES (1)")
    sub_columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(download_subscriptions)")).fetchall()}
    for legacy_column in ("live_upper", "live_offset", "revision"):
        if legacy_column in sub_columns:
            await conn.execute(f"ALTER TABLE download_subscriptions DROP COLUMN {legacy_column}")


async def _seed_default_settings(conn: aiosqlite.Connection) -> None:
    default_settings = {
        "sync_text": "1",
        "sync_photo": "1",
        "sync_video": "1",
        "sync_document": "1",
        "sync_sticker": "1",
        "sync_gif": "1",
        "sync_audio": "1",
        "sync_voice": "1",
    }
    for key, value in default_settings.items():
        await conn.execute(
            "INSERT OR IGNORE INTO global_settings (setting_key, setting_value) VALUES (?, ?)",
            (key, value),
        )


def _read_legacy_saved_owner() -> int:
    session_path = pyrogram_user_session_base().with_suffix(".session")
    if not session_path.is_file():
        return 0
    try:
        with closing(sqlite3.connect(session_path.resolve().as_uri() + "?mode=ro", uri=True)) as session:
            rows = session.execute("SELECT user_id, is_bot FROM sessions LIMIT 2").fetchall()
        if len(rows) == 1 and rows[0][1] == 0 and type(rows[0][0]) is int and rows[0][0] > 0:
            return rows[0][0]
    except (sqlite3.Error, TypeError, ValueError, OSError):
        pass
    return 0


async def _freeze_legacy_saved_owner(conn: aiosqlite.Connection) -> bool:
    existing = await (await conn.execute(
        "SELECT setting_value FROM global_settings WHERE setting_key = 'saved_messages_legacy_owner_id'"
    )).fetchone()
    if existing:
        return False
    legacy = await (await conn.execute(
        "SELECT 1 FROM message_mappings WHERE target_channel_id = -1 "
        "UNION ALL SELECT 1 FROM channel_mappings WHERE target_id = -1 AND last_polled_message_id > 0 LIMIT 1"
    )).fetchone()
    owner_id = _read_legacy_saved_owner() if legacy else 0
    await conn.execute(
        "INSERT INTO global_settings (setting_key, setting_value) VALUES ('saved_messages_legacy_owner_id', ?)",
        (str(owner_id),),
    )
    return bool(legacy and owner_id == 0)


async def init_db():
    warning = "旧收藏夹断点的账号归属无法确认，已隔离保留，当前登录账号不会自动继承。"
    async def action(conn: aiosqlite.Connection):

        state._compiled_filter_rules = None
        await conn.execute("BEGIN IMMEDIATE")
        await _migrate_channel_mappings(conn)
        await _migrate_message_mappings(conn)
        await _ensure_supporting_tables(conn)
        await _ensure_download_tables(conn)
        await _seed_default_settings(conn)
        unknown_owner = await _freeze_legacy_saved_owner(conn)
        if unknown_owner:
            await conn.execute("INSERT INTO system_logs (level, message) VALUES ('WARNING', ?)", (warning,))
        return unknown_owner

    unknown_legacy_owner = await _run_in_db(action, commit=True)
    if unknown_legacy_owner:
        logging.getLogger("tg-channel-sync").warning(warning)
