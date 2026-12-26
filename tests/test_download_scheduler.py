import asyncio
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import database
from storage import connection as db_connection, logs as db_logs, schema as db_schema, state as db_state
from sync_worker.downloads import files, scheduler
from web.routes import downloads as api_downloads


def make_message(msg_id, data, filename="movie.mp4"):
    doc = SimpleNamespace(file_size=len(data), file_name=filename, file_unique_id=f"uid-{msg_id}")
    return SimpleNamespace(
        id=msg_id, date=datetime(2026, 12, 17, tzinfo=timezone.utc), empty=False, service=False,
        document=doc, video=None, photo=None, audio=None, animation=None, voice=None, sticker=None,
        caption="说明文字", text=None,
    )


class FakeClient:
    def __init__(self, owner_id=555):
        self.me = SimpleNamespace(id=owner_id)
        self.is_initialized = True
        self.messages = {}

    async def get_chat(self, ref):
        return SimpleNamespace(id=-100777, type="channel", title="测试频道", username="demo777")

    async def get_chat_history(self, chat_id, limit=0, offset_id=0):
        items = sorted(
            (m for m in self.messages.values() if not offset_id or m.id < offset_id),
            key=lambda m: m.id, reverse=True,
        )
        for item in items[:limit or None]:
            yield item

    async def get_messages(self, chat_id, msg_id):
        return self.messages.get(msg_id)

    async def stream_media(self, message, offset=0):
        data = b"x" * 2000
        yield data[offset * 1024 * 1024:]


class DownloadIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = ExitStack()
        temp_root = Path(__file__).resolve().parents[1] / "temp"
        temp_root.mkdir(exist_ok=True)
        self.temp_dir = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=temp_root)))
        self.download_root = self.temp_dir / "download"
        self.download_root.mkdir()
        await database.close_db()
        self.stack.enter_context(patch.object(db_state, "DB_FILE", str(self.temp_dir / "db.sqlite")))
        self.stack.enter_context(patch.object(db_connection, "ensure_runtime_dirs", lambda: None))
        self.stack.enter_context(patch.object(db_logs, "get_config", return_value={"sync": {}}))
        self.stack.enter_context(patch.object(
            db_schema, "pyrogram_user_session_base",
            return_value=self.temp_dir / "session", create=True,
        ))
        self.stack.enter_context(patch.object(
            files.app_paths, "download_dir", return_value=self.download_root
        ))
        self.stack.enter_context(patch.dict("os.environ", {"TG_SYNC_REQUIRE_DOWNLOAD_MOUNT": ""}))
        self.client = FakeClient()
        self.stack.enter_context(patch.object(scheduler, "_ready_client", lambda: self.client))
        self.stack.enter_context(patch.object(
            database, "add_msg_log", AsyncMock(), create=True
        ))
        await database.init_db()
        await database.add_log("INFO", "init") if hasattr(database, "add_log") else None

    async def asyncTearDown(self):
        await database.close_db()
        self.stack.close()

    async def test_history_download_dedupes_even_after_file_moved_or_deleted(self):
        self.client.messages[10] = make_message(10, b"x" * 2000)
        row = await scheduler.create_subscription({
            "source": "@demo777", "folder": "电影", "mode": "history", "history": "range",
            "start_id": 10, "end_id": 10, "media_types": ["document"], "min_bytes": 0,
            "max_bytes": 0, "include_extensions": [], "exclude_extensions": [], "save_caption": True,
        })
        subscription = {**row, **row["options"]}
        await scheduler._scan_subscription(self.client, row)
        items, total = await database.list_download_tasks(555)
        self.assertEqual(total, 1)

        settings = await database.get_download_settings()
        task = await database.claim_download_task(555)
        await scheduler._run_worker(task, settings)
        done_task = await database.get_download_task(task["id"])
        self.assertEqual(done_task["status"], "done")
        saved_file = self.download_root / done_task["file_path"]
        self.assertTrue(saved_file.is_file())
        self.assertTrue(saved_file.with_suffix(".txt").is_file())

        saved_file.rename(saved_file.with_name("manual-renamed.mp4"))
        rescan_row = await database.get_download_subscription(row["id"])
        await scheduler._scan_subscription(self.client, rescan_row)
        after_rescan, total_after_rescan = await database.list_download_tasks(555, view="records")
        self.assertEqual(total_after_rescan, 1)
        self.assertEqual(after_rescan[0]["status"], "done")

        self.assertTrue(await database.retry_download_task(task["id"], owner_user_id=555, redownload=True))
        queued = await database.get_download_task(task["id"])
        self.assertEqual(queued["status"], "pending")
        self.assertEqual(queued["downloaded_bytes"], 0)
        await scheduler._run_worker(await database.claim_download_task(555), settings)
        redownloaded, _ = await database.list_download_tasks(555, view="records")
        self.assertEqual(redownloaded[0]["status"], "done")
        _, total_after = await database.list_download_tasks(555)
        self.assertEqual(total_after, 0)

    async def test_pause_and_stale_worker_cannot_overwrite_requeued_task(self):
        await database.update_download_settings({"min_free_gb": 0})
        sub_id = await database.create_download_subscription(
            555, -100777, title="t", username="u",
            options={"mode": "history", "folder": "t"}, cursors={"history_cursor": 0},
        )
        await database.save_download_scan(sub_id, {}, [{
            "owner_user_id": 555, "chat_id": -100777, "message_id": 1, "media_index": 0,
            "media_type": "document", "file_unique_id": "u1", "file_name": "a.bin",
            "file_path": "t/2026-12/a.bin", "caption_text": "", "size_bytes": 100,
        }])
        first = await database.claim_download_task(555)
        self.assertIsNotNone(first)
        self.assertFalse(await database.retry_download_task(first["id"], owner_user_id=555))
        await database.requeue_subscription_tasks(sub_id)
        fresh = await database.claim_download_task(555)
        self.assertEqual(fresh["attempts"], first["attempts"] + 1)
        self.assertFalse(await database.mark_download_task_done(first["id"], first["attempts"], "t/x", ""))
        self.assertTrue(await database.mark_download_task_done(fresh["id"], fresh["attempts"], "t/x", ""))

    async def test_http_subscription_ownership_and_settings(self):
        created = await api_downloads.add_subscription(api_downloads.SubscriptionPayload(
            source="@demo777", media_types=["document"],
        ))
        self.assertEqual(created["status"], "success")
        self.client.me.id = 999
        other_view = await api_downloads.get_downloads()
        self.assertEqual(other_view["subscriptions"], [])
        with self.assertRaises(Exception):
            await api_downloads.pause_subscription(created["subscription"]["id"])
