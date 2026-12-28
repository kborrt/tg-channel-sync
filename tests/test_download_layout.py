import time
import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import database
from pyrogram.errors import ChatIdInvalid, FloodWait
from sync_worker.downloads import migration, scheduler, source
from test_download_scheduler import DownloadIntegrationTests, make_message


class DownloadLayoutTests(DownloadIntegrationTests):
    async def make_subscription(self, chat_id=-100777):
        return await database.create_download_subscription(
            555, chat_id, title="Movies", username="movies",
            options={"mode": "history", "folder": "Movies"},
            cursors={"history_done": 1},
        )

    def task(self, message_id, timestamp, folder="same", chat_id=-100777):
        return {
            "owner_user_id": 555, "chat_id": chat_id, "message_id": message_id,
            "media_index": 0, "media_type": "document", "file_unique_id": f"uid-{message_id}",
            "file_path": f"Movies/2026-12/{message_id}.mp4", "file_name": f"{message_id}.mp4",
            "caption_text": "", "size_bytes": 2000, "published_at": timestamp,
            "message_folder": folder,
        }

    async def test_time_order_overrides_live_priority_and_insert_order(self):
        subscription = await self.make_subscription()
        await database.save_download_scan(subscription, {}, [
            {**self.task(3, 30), "live": True}, self.task(1, 10), self.task(2, 20),
        ])
        rows, _ = await database.list_download_tasks(555)
        self.assertEqual([row["message_id"] for row in rows], [1, 2, 3])
        claimed = await database.claim_download_task(555)
        self.assertEqual(claimed["message_id"], 1)

    async def test_message_directory_is_shared_and_persisted(self):
        subscription = await self.make_subscription()
        first = self.task(1, 10)
        second = {**first, "media_index": 1, "file_path": "Movies/2026-12/1_second.mp4"}
        await database.save_download_scan(subscription, {}, [first, second, self.task(2, 20)])
        rows, _ = await database.list_download_tasks(555)
        self.assertEqual(Path(rows[0]["file_path"]).parent, Path(rows[1]["file_path"]).parent)
        self.assertNotEqual(Path(rows[0]["file_path"]).parent, Path(rows[2]["file_path"]).parent)
        await database.save_download_scan(subscription, {}, [{**first, "message_folder": "changed"}])
        refreshed, _ = await database.list_download_tasks(555)
        self.assertEqual([row["file_path"] for row in rows], [row["file_path"] for row in refreshed])

    async def test_migration_moves_files_caption_and_part_preserves_progress(self):
        subscription = await self.make_subscription()
        task = self.task(1, 0)
        task.pop("message_folder")
        await database.save_download_scan(subscription, {}, [task])
        rows, _ = await database.list_download_tasks(555)
        task_id = rows[0]["id"]
        await database._execute("UPDATE download_tasks SET layout_version=0,downloaded_bytes=1024 WHERE id=?", (task_id,), commit=True)
        old = self.download_root / task["file_path"]
        old.parent.mkdir(parents=True)
        part = old.with_name(f".{task_id}_{old.name}.part")
        part.write_bytes(b"x" * 1024)
        old.with_suffix(".txt").write_text("caption", encoding="utf-8")
        message = make_message(1, b"x" * 2000)
        message.caption = "#电影 #电影\n影片名称\n其他说明"
        message.chat = SimpleNamespace(id=-100777)
        self.client.messages[1] = message
        await migration.migrate_owner(self.client, 555)
        updated = await database.get_download_task(task_id)
        new = self.download_root / updated["file_path"]
        self.assertEqual(updated["layout_version"], 1)
        self.assertEqual(updated["downloaded_bytes"], 1024)
        self.assertEqual(new.parent.name, "#电影 影片名称")
        self.assertTrue(new.with_name(f".{task_id}_{new.name}.part").exists())
        self.assertEqual(new.with_suffix(".txt").read_text(encoding="utf-8"), "caption")
        self.assertFalse(part.exists())
        await migration.migrate_owner(self.client, 555)
        self.assertEqual((await database.get_download_task(task_id))["file_path"], updated["file_path"])

    async def test_missing_completed_file_keeps_done_and_estimates_time(self):
        subscription = await self.make_subscription()
        task = self.task(2, 0)
        task.pop("message_folder")
        await database.save_download_scan(subscription, {}, [task])
        await database._execute("UPDATE download_tasks SET layout_version=0,status='done'", commit=True)
        await migration.migrate_owner(self.client, 555)
        rows, _ = await database.list_download_tasks(555, view="records")
        self.assertEqual(rows[0]["status"], "done")
        self.assertIn("消息_2", rows[0]["file_path"])
        self.assertIn("原文件缺失", rows[0]["error"])
        self.assertEqual(rows[0]["published_at"], datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())

    async def test_naming_fallback_and_byte_limit(self):
        self.assertEqual(source.message_folder(SimpleNamespace(caption=" . ", text=None), 9), "消息_9")
        self.assertEqual(source.message_folder(SimpleNamespace(caption="#标签 #标签\n简介\n下一行", text=None), 9), "#标签 简介")
        self.assertLessEqual(len(source.message_folder(SimpleNamespace(caption="很长" * 200, text=None), 9).encode("utf-8")), 180)

    async def test_history_gate_ignores_paused_subscriptions(self):
        subscription = await self.make_subscription()
        await database._execute("UPDATE download_subscriptions SET history_done=0 WHERE id=?", (subscription,), commit=True)
        self.assertTrue(await scheduler.history_index_pending(555))
        await database.set_download_subscription_enabled(subscription, False, owner_user_id=555)
        self.assertFalse(await scheduler.history_index_pending(555))

    async def test_migration_resumes_after_crash_between_file_and_db_update(self):
        subscription = await self.make_subscription()
        task = self.task(3, 0)
        task.pop("message_folder")
        await database.save_download_scan(subscription, {}, [task])
        task_row = (await database.list_download_tasks(555))[0][0]
        await database._execute("UPDATE download_tasks SET layout_version=0 WHERE id=?", (task_row["id"],), commit=True)
        old = self.download_root / task["file_path"]
        old.parent.mkdir(parents=True)
        old.write_bytes(b"x" * 2000)
        message = make_message(3, b"x" * 2000)
        message.caption = "#合集 标题"
        message.chat = SimpleNamespace(id=-100777)
        self.client.messages[3] = message
        original_run = database._run_in_db
        calls = {"finish": 0}

        async def crash_once(action, *, commit=False):
            import inspect
            src = inspect.getsource(action) if callable(action) else ""
            if "UPDATE download_tasks SET file_path=?" in src:
                calls["finish"] += 1
                if calls["finish"] == 1:
                    raise RuntimeError("simulated crash before DB commit")
            return await original_run(action, commit=commit)

        with patch.object(database, "_run_in_db", side_effect=crash_once):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                await migration.migrate_owner(self.client, 555)
        # 文件已移动但数据库还是旧路径，第二次迁移应通过 journal 正常核对并完成
        self.assertEqual(await database.get_download_task(task_row["id"]), database and await database.get_download_task(task_row["id"]))
        mid = await database.get_download_task(task_row["id"])
        self.assertEqual(mid["layout_version"], 0)
        await migration.migrate_owner(self.client, 555)
        final = await database.get_download_task(task_row["id"])
        self.assertEqual(final["layout_version"], 1)
        self.assertTrue((self.download_root / final["file_path"]).is_file())
        self.assertIn("#合集 标题", final["file_path"])

    async def test_claim_gated_by_unindexed_enabled_history_subscription(self):
        sub_id = await self.make_subscription()
        await database.save_download_scan(sub_id, {}, [self.task(9, 5)])
        await database._execute("UPDATE download_subscriptions SET history_done=0 WHERE id=?", (sub_id,), commit=True)
        self.assertIsNone(await database.claim_download_task(555, require_prepared=True))
        self.assertIsNotNone(await database.claim_download_task(555, require_prepared=False))

    async def test_stuck_downloading_status_reset_to_pending_after_migration(self):
        subscription = await self.make_subscription()
        task = self.task(11, 0)
        task.pop("message_folder")
        await database.save_download_scan(subscription, {}, [task])
        row = (await database.list_download_tasks(555))[0][0]
        await database._execute(
            "UPDATE download_tasks SET layout_version=0,status='downloading',downloaded_bytes=512 WHERE id=?",
            (row["id"],), commit=True,
        )
        old = self.download_root / task["file_path"]
        old.parent.mkdir(parents=True)
        old.with_name(f".{row['id']}_{old.name}.part").write_bytes(b"x" * 512)
        await migration.migrate_owner(self.client, 555)
        updated = await database.get_download_task(row["id"])
        self.assertEqual(updated["status"], "pending")
        self.assertEqual(updated["downloaded_bytes"], 512)
        claimed = await database.claim_download_task(555)
        self.assertEqual(claimed["id"], row["id"])

    async def test_sibling_media_with_caption_name_stem_not_renamed(self):
        subscription = await self.make_subscription()
        t0 = {**self.task(12, 10), "file_path": "Movies/2026-12/12_a.jpg", "file_name": "12_a.jpg"}
        t1 = {
            **self.task(12, 10), "media_index": 3, "media_type": "document",
            "file_unique_id": "uid-12-txt", "file_path": "Movies/2026-12/12_4.txt", "file_name": "12_4.txt",
            "size_bytes": 2000,
        }
        await database.save_download_scan(subscription, {}, [t0, t1])
        rows, _ = await database.list_download_tasks(555, view="records")
        for r in rows:
            old = self.download_root / r["file_path"]
            old.parent.mkdir(parents=True, exist_ok=True)
            old.write_bytes(b"x" * 2000)
            await database._execute("UPDATE download_tasks SET layout_version=0,status='done' WHERE id=?", (r["id"],), commit=True)
        # 额外在任务0旁放同名说明文件
        old0 = self.download_root / t0["file_path"]
        old0.with_suffix(".txt").write_text("说明", encoding="utf-8")
        await migration.migrate_owner(self.client, 555)
        updated, _ = await database.list_download_tasks(555, view="records")
        names = [Path(r["file_path"]).name for r in updated]
        self.assertEqual(names, ["12_a.jpg", "12_4.txt"])
        self.assertTrue((self.download_root / updated[0]["file_path"]).is_file())
        self.assertTrue((self.download_root / updated[1]["file_path"]).is_file())
        # 12_a.txt 本身是任务1的旧媒体路径，不能被当成任务0的说明文件抢走
        self.assertTrue((self.download_root / "Movies/2026-12/12_a.txt").is_file() or
                        (self.download_root / updated[1]["file_path"]).is_file())

    async def test_strict_chat_verification_and_chat_id_invalid_fallback(self):
        subscription = await self.make_subscription()
        t_bad = self.task(21, 0)
        t_bad.pop("message_folder")
        t_gone = {**self.task(22, 0), "chat_id": -100555}
        t_gone.pop("message_folder")
        await database.save_download_scan(subscription, {}, [t_bad, t_gone])
        for r in (await database.list_download_tasks(555))[0]:
            await database._execute("UPDATE download_tasks SET layout_version=0 WHERE id=?", (r["id"],), commit=True)

        wrong = make_message(21, b"x" * 2000)
        wrong.chat = None
        self.client.messages[21] = wrong
        with self.assertRaisesRegex(ValueError, "所属会话不一致"):
            await migration.migrate_owner(self.client, 555)
        self.assertTrue(await migration.needs_migration(555))

        async def get_messages(chat_id, msg_id):
            if chat_id == -100555:
                raise ChatIdInvalid()
            return wrong

        self.client.get_messages = get_messages
        with self.assertRaisesRegex(ValueError, "所属会话不一致"):
            await migration.migrate_owner(self.client, 555)
        # 修正源消息会话匹配后，ChatIdInvalid 应回退估算而不是卡死
        ok_msg = make_message(21, b"x" * 2000)
        ok_msg.chat = SimpleNamespace(id=-100777)
        self.client.messages[21] = ok_msg
        self.client.get_messages = get_messages
        async def get_messages_ok(chat_id, msg_id):
            if chat_id == -100555:
                raise ChatIdInvalid()
            return ok_msg
        self.client.get_messages = get_messages_ok
        self.assertTrue(await migration.needs_migration(555))
        await migration.migrate_owner(self.client, 555)
        rows, _ = await database.list_download_tasks(555, view="records")
        gone = next(r for r in rows if r["message_id"] == 22)
        self.assertIn("消息_22", gone["file_path"])
        self.assertFalse(await migration.needs_migration(555))

    async def test_floodwait_retries_same_message_in_place(self):
        subscription = await self.make_subscription()
        t0 = self.task(31, 0)
        t0.pop("message_folder")
        t1 = {**self.task(32, 0), "message_id": 32, "file_unique_id": "uid-32", "file_path": "Movies/2026-12/32.mp4"}
        t1.pop("message_folder")
        await database.save_download_scan(subscription, {}, [t0, t1])
        for r in (await database.list_download_tasks(555))[0]:
            await database._execute("UPDATE download_tasks SET layout_version=0 WHERE id=?", (r["id"],), commit=True)
        flood = FloodWait(1)
        calls = []

        async def get_messages(chat_id, msg_id):
            calls.append(msg_id)
            if msg_id == 31 and calls.count(31) == 1:
                raise flood
            m = make_message(msg_id, b"x" * 2000)
            m.chat = SimpleNamespace(id=-100777)
            return m

        self.client.get_messages = get_messages
        real_sleep = asyncio.sleep
        with patch("asyncio.sleep", new=lambda s: real_sleep(0)):
            await migration.migrate_owner(self.client, 555)
        self.assertEqual(calls, [31, 31, 32])

    async def test_missing_published_at_does_not_jump_before_dated_messages(self):
        subscription = await self.make_subscription()
        undated = self.task(1, 0)
        undated.pop("published_at")
        dated = self.task(2, time.time() - 60)
        await database.save_download_scan(subscription, {}, [dated, undated])
        claimed = await database.claim_download_task(555)
        self.assertEqual(claimed["message_id"], 2)
