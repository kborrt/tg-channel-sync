import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import database
from storage import connection as db_connection
from storage import logs as db_logs
from storage import schema as db_schema
from storage import state as db_state


class DownloadDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        project_root = Path(__file__).resolve().parents[1]
        temp_root = project_root / "temp"
        temp_root.mkdir(exist_ok=True)
        self.stack = ExitStack()
        self.temp_dir = self.stack.enter_context(tempfile.TemporaryDirectory(dir=temp_root))
        self.database_file = Path(self.temp_dir) / "download-test.db"
        await database.close_db()
        self.stack.enter_context(patch.object(db_state, "DB_FILE", str(self.database_file)))
        self.stack.enter_context(patch.object(db_connection, "ensure_runtime_dirs", lambda: None))
        self.stack.enter_context(patch.object(db_logs, "get_config", return_value={"sync": {}}))
        self.stack.enter_context(
            patch.object(
                db_schema,
                "pyrogram_user_session_base",
                return_value=Path(self.temp_dir) / "user-session",
                create=True,
            )
        )
        await database.init_db()

    async def asyncTearDown(self):
        await database.close_db()
        self.stack.close()

    async def test_account_ownership_pause_and_resume_gate_task_claims(self):
        subscription_id = await database.create_download_subscription(
            111,
            -1001,
            title="Movies",
            username="movies",
            options={"mode": "history"},
            cursors={"history_cursor": 20},
        )
        task = {
            "owner_user_id": 111,
            "chat_id": -1001,
            "message_id": 20,
            "media_index": 0,
            "media_type": "video",
            "file_unique_id": "file-20",
            "file_name": "20_movie.mp4",
            "file_path": "Movies/2026-12/20_movie.mp4",
            "caption_text": "",
            "size_bytes": 1024,
        }
        await database.save_download_scan(subscription_id, {}, [task])

        self.assertIsNone(await database.claim_download_task(222))
        claimed = await database.claim_download_task(111)
        self.assertEqual(claimed["status"], "downloading")
        await database.requeue_all_downloading_tasks()
        await database.set_download_subscription_enabled(
            subscription_id, False, owner_user_id=111
        )
        self.assertIsNone(await database.claim_download_task(111))

        await database.set_download_subscription_enabled(
            subscription_id, True, owner_user_id=111
        )
        claimed = await database.claim_download_task(111)
        self.assertEqual(claimed["id"], 1)

    async def test_readding_deleted_subscription_reuses_its_download_deduplication(self):
        subscription_id = await database.create_download_subscription(
            111,
            -1001,
            title="Movies",
            username="movies",
            options={"mode": "history"},
            cursors={"history_cursor": 20},
        )
        task = {
            "owner_user_id": 111,
            "chat_id": -1001,
            "message_id": 20,
            "media_index": 0,
            "media_type": "video",
            "file_unique_id": "file-20",
            "file_name": "20_movie.mp4",
            "file_path": "Movies/2026-12/20_movie.mp4",
            "caption_text": "",
            "size_bytes": 1024,
        }
        await database.save_download_scan(subscription_id, {}, [task])
        claimed = await database.claim_download_task(111)
        self.assertTrue(await database.mark_download_task_done(
            claimed["id"], claimed["attempts"],
            file_path=task["file_path"], publish_hash="verified-hash",
        ))
        self.assertFalse(await database.mark_download_task_done(
            claimed["id"], claimed["attempts"],
            file_path=task["file_path"], publish_hash="stale",
        ))
        self.assertTrue(
            await database.delete_download_subscription(subscription_id, owner_user_id=111)
        )

        restored_id = await database.create_download_subscription(
            111,
            -1001,
            title="Movies renamed",
            username="movies",
            options={"mode": "both"},
            cursors={"history_cursor": -1, "live_cursor": 20},
        )
        self.assertEqual(restored_id, subscription_id)
        await database.save_download_scan(restored_id, {}, [task])
        task_rows, total_tasks = await database.list_download_tasks(111, view="records")
        self.assertEqual(total_tasks, 1)
        restored = await database.get_download_subscription(restored_id)
        self.assertFalse(restored["deleted"])
        self.assertTrue(restored["enabled"])
        self.assertEqual((await database.get_download_task(1))["status"], "done")


if __name__ == "__main__":
    unittest.main()
