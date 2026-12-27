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
        self.histories = {}
        self.chats = {}

    async def get_chat(self, ref):
        if ref in self.chats:
            return self.chats[ref]
        return SimpleNamespace(id=-100777, type="channel", title="测试频道", username="demo777")

    async def get_chat_history(self, chat_id, limit=0, offset_id=0):
        pool = self.histories.get(chat_id, self.messages)
        items = sorted(
            (m for m in pool.values() if not offset_id or m.id < offset_id),
            key=lambda m: m.id, reverse=True,
        )
        for item in items[:limit or None]:
            yield item

    async def get_messages(self, chat_id, msg_id):
        pool = self.histories.get(chat_id, self.messages)
        return pool.get(msg_id)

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

    async def test_saved_and_private_subscriptions_are_account_scoped_and_keep_source_type(self):
        friend_chat = SimpleNamespace(id=888, type="private", first_name="好友", username="friend888", title=None)
        self.client.chats[888] = friend_chat
        self.client.chats["@friend888"] = friend_chat
        self.client.histories[555] = {1: make_message(1, b"saved-1")}
        self.client.histories[888] = {
            1: make_message(1, b"dm-in"),
            2: make_message(2, b"dm-out"),
        }
        self.client.histories[555][1].chat = SimpleNamespace(id=555)
        for item in self.client.histories[888].values():
            item.chat = SimpleNamespace(id=888)
        self.client.histories[555][1].document.file_unique_id = "saved-u1"
        for idx, item in enumerate(self.client.histories[888].values(), start=1):
            item.document.file_unique_id = f"dm-u{idx}"

        saved_res = await api_downloads.add_subscription(api_downloads.SubscriptionPayload(
            source_type="saved", source="ignored-input", media_types=["document"], mode="history", history="all",
        ))
        saved_sub = saved_res["subscription"]
        self.assertEqual(saved_sub["source_type"], "saved")
        self.assertEqual(saved_sub["source"], "saved")
        self.assertEqual(saved_sub["chat_id"], 555)

        dm_res = await api_downloads.add_subscription(api_downloads.SubscriptionPayload(
            source_type="private", source="888", folder="好友归档",
            media_types=["document"], mode="both", history="all",
        ))
        dm_sub = dm_res["subscription"]
        self.assertEqual(dm_sub["source_type"], "private")
        self.assertEqual(dm_sub["chat_id"], 888)
        self.assertEqual(dm_sub["source"], "@friend888")

        bot_chat = SimpleNamespace(id=909, type="bot", first_name="资源Bot", username="res_bot", title=None)
        self.client.chats["@res_bot"] = bot_chat
        self.client.histories[909] = {5: make_message(5, b"bot-file")}
        self.client.histories[909][5].chat = SimpleNamespace(id=909)
        self.client.histories[909][5].document.file_unique_id = "bot-u5"
        bot_res = await api_downloads.add_subscription(api_downloads.SubscriptionPayload(
            source_type="private", source="@res_bot", media_types=["document"],
            mode="history", history="all",
        ))
        self.assertEqual(bot_res["subscription"]["source_type"], "private")
        self.assertEqual(bot_res["subscription"]["chat_id"], 909)

        # 重复添加同一私聊复用同一订阅行
        dup = await api_downloads.add_subscription(api_downloads.SubscriptionPayload(
            source_type="private", source="888", folder="好友归档", media_types=["document"],
            mode="both", history="all",
        ))
        self.assertEqual(dup["subscription"]["id"], dm_sub["id"])

        for row in await database.list_download_subscriptions(555):
            await scheduler._scan_subscription(self.client, row)

        records, total = await database.list_download_tasks(555, view="records", limit=100)
        self.assertEqual(total, 4)
        self.assertEqual({r["chat_id"] for r in records}, {555, 888, 909})
        self.assertTrue(all(
            Path(r["file_path"]).parts[0] in {"收藏夹", "好友归档", "资源Bot"} for r in records
        ))

        # 切换账号后看不到原账号的收藏夹/私聊订阅
        self.client.me.id = 777
        other_view = await api_downloads.get_downloads()
        self.assertEqual(other_view["subscriptions"], [])
        saved_other = await scheduler.create_subscription({
            "source_type": "saved", "source": "", "mode": "realtime",
            "history": "recent", "media_types": ["document"],
        })
        self.assertEqual(saved_other["chat_id"], 777)
        self.assertNotEqual(saved_other["id"], saved_sub["id"])

        # 切回原账号并尝试在编辑接口篡改 source_type，实际保持不变
        self.client.me.id = 555
        updated = await api_downloads.update_subscription(
            dm_sub["id"],
            api_downloads.SubscriptionPayload(
                source_type="saved", source="something-else", folder="新目录",
                media_types=["document"], mode="history", history="recent",
            ),
        )
        self.assertEqual(updated["status"], "success")
        refreshed = await database.get_download_subscription(dm_sub["id"])
        self.assertEqual(refreshed["options"]["source_type"], "private")
        self.assertEqual(refreshed["options"]["folder"], "新目录")
        self.assertEqual(refreshed["chat_id"], 888)

        # 删除后重新添加同一私聊，复用原订阅与原下载记录
        self.assertTrue(await database.delete_download_subscription(dm_sub["id"], owner_user_id=555))
        readded = await scheduler.create_subscription({
            "source_type": "private", "source": "888", "mode": "history",
            "history": "all", "folder": "好友归档", "media_types": ["document"],
        })
        self.assertEqual(readded["id"], dm_sub["id"])
        await scheduler._scan_subscription(self.client, readded)
        _, total_after = await database.list_download_tasks(555, view="records", limit=100)
        self.assertEqual(total_after, 4)

    async def test_run_scheduler_concurrency_registers_callbacks_and_drains_queue(self):
        await database.update_download_settings({"concurrency": 3, "min_free_gb": 0})
        sub_id = await database.create_download_subscription(
            555, -100777, title="并发测试", username="demo777",
            options={"mode": "history", "folder": "并发测试"},
            cursors={"history_cursor": 0, "history_done": 1, "live_cursor": 5},
        )
        for idx in range(1, 7):
            self.client.messages[idx] = make_message(idx, b"x" * 2000, f"{idx}_file.mp4")
            await database.save_download_scan(sub_id, {}, [{
                "owner_user_id": 555, "chat_id": -100777, "message_id": idx, "media_index": 0,
                "media_type": "document", "file_unique_id": f"uid-{idx}",
                "file_name": f"{idx}_file.mp4", "file_path": f"并发测试/{idx}_file.mp4",
                "caption_text": "", "size_bytes": 2000,
            }])

        real_sleep = asyncio.sleep
        error_logs = []
        orig_add_log = database.add_sys_log

        async def capture_log(level, msg, *args, **kwargs):
            if level == "ERROR":
                error_logs.append(msg)
            return await orig_add_log(level, msg, *args, **kwargs)

        async def fast_sleep(seconds):
            await real_sleep(min(0.01, seconds))

        async def slow_stream(message, offset=0):
            await real_sleep(0.02)
            yield b"x" * 2000

        self.client.stream_media = slow_stream
        with patch("asyncio.sleep", side_effect=fast_sleep), patch.object(
            database, "add_sys_log", side_effect=capture_log
        ):
            loop_task = asyncio.create_task(scheduler.run_scheduler())
            for _ in range(300):
                stats = (await database.get_download_stats(555))["stats"]
                if stats["done"]["count"] == 6 and not scheduler.active_workers:
                    break
                await real_sleep(0.05)
            scheduler.shutdown_event.set()
            try:
                await asyncio.wait_for(loop_task, timeout=5)
            finally:
                scheduler.shutdown_event.clear()
                for worker in tuple(scheduler.active_workers):
                    worker.cancel()
                await asyncio.gather(*tuple(scheduler.active_workers), return_exceptions=True)
                scheduler.active_workers.clear()

        self.assertEqual(error_logs, [])
        self.assertEqual(scheduler.active_workers, {})
        stats = (await database.get_download_stats(555))["stats"]
        self.assertEqual(stats["done"]["count"], 6)
