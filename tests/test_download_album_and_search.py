from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import database
from fastapi import HTTPException
from sync_worker.downloads import migration, scheduler
from web.routes import downloads as api_downloads
from test_download_scheduler import DownloadIntegrationTests


def photo(msg_id, gid, date, caption=""):
    img = SimpleNamespace(file_size=2048, file_name="", file_unique_id=f"photo-{msg_id}")
    return SimpleNamespace(
        id=msg_id, date=date, empty=False, service=False, media_group_id=gid,
        photo=img, video=None, document=None, audio=None, animation=None, voice=None, sticker=None,
        caption=caption or None, text=None,
        chat=SimpleNamespace(id=-100777),
    )


def video(msg_id, gid, date, name="movie.mp4", caption=""):
    vid = SimpleNamespace(file_size=4096, file_name=name, file_unique_id=f"video-{msg_id}")
    return SimpleNamespace(
        id=msg_id, date=date, empty=False, service=False, media_group_id=gid,
        photo=None, video=vid, document=None, audio=None, animation=None, voice=None, sticker=None,
        caption=caption or None, text=None,
        chat=SimpleNamespace(id=-100777),
    )


class AlbumAndSearchTests(DownloadIntegrationTests):
    def _fake_album_client(self, messages):
        chat = SimpleNamespace(id=-100777, type="channel", title="相册测试", username="demo777")
        self.client.chats["@demo777"] = chat
        all_map = {m.id: m for m in messages}

        async def history(chat_id, limit=0, offset_id=0):
            items = sorted(all_map.values(), key=lambda m: m.id, reverse=True)
            items = [m for m in items if not offset_id or m.id < offset_id]
            for item in items[:limit or None]:
                yield item

        async def get_messages(chat_id, msg_id):
            return all_map.get(msg_id)

        async def get_media_group(chat_id, msg_id):
            target = all_map.get(msg_id)
            gid = getattr(target, "media_group_id", None) if target else None
            return sorted([m for m in all_map.values() if m.media_group_id == gid], key=lambda m: m.id)

        self.client.get_chat_history = history
        self.client.get_messages = get_messages
        self.client.get_media_group = get_media_group

    async def test_album_one_tagged_video_three_photos_share_folder(self):
        dt = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
        msgs = [
            video(14016, "555", dt, caption="#电影 #动作\n午夜场"),
            photo(14017, "555", dt), photo(14018, "555", dt), photo(14019, "555", dt),
        ]
        self._fake_album_client(msgs)
        sub = await scheduler.create_subscription({
            "source": "@demo777", "folder": "电影资源", "mode": "history", "history": "all",
            "media_types": ["video", "photo"],
        })
        await scheduler._scan_subscription(self.client, await database.get_download_subscription(sub["id"]))
        rows, total = await database.list_download_tasks(555, view="queue")
        self.assertEqual(total, 4)
        dirs = {Path(r["file_path"]).parent.as_posix() for r in rows}
        self.assertEqual(len(dirs), 1)
        self.assertIn("#电影", next(iter(dirs)))
        self.assertNotIn("消息_14017", next(iter(dirs)))
        self.assertTrue(all(r["group_key"] == "g:555" for r in rows))
        self.assertEqual({r["group_published_at"] for r in rows}, {dt.timestamp()})

    async def test_album_without_text_uses_first_message_id_fallback(self):
        dt = datetime(2026, 12, 10, tzinfo=timezone.utc)
        msgs = [video(10, "777", dt, caption=""), photo(11, "777", dt)]
        self._fake_album_client(msgs)
        sub = await scheduler.create_subscription({
            "source": "@demo777", "mode": "history", "history": "all", "media_types": ["video", "photo"],
        })
        await scheduler._scan_subscription(self.client, await database.get_download_subscription(sub["id"]))
        rows, _ = await database.list_download_tasks(555)
        self.assertTrue(all(Path(r["file_path"]).parent.name == "消息_10" for r in rows))

    async def test_album_spanning_two_scans_merges_into_one_dir(self):
        from sync_worker.downloads import source as src
        dt = datetime(2026, 12, 10, tzinfo=timezone.utc)
        first_half = [video(20, "888", dt, caption="#合集\n首条视频"), photo(21, "888", dt)]
        self._fake_album_client(first_half)
        sub = await scheduler.create_subscription({
            "source": "@demo777", "mode": "history", "history": "all", "media_types": ["video", "photo"],
        })
        row1 = await database.get_download_subscription(sub["id"])
        sv1 = {**row1, **row1["options"], "history": "all"}
        tasks1, cursors1 = await src.scan_page(self.client, sv1, live=False)
        await database.save_download_scan(sub["id"], cursors1, [
            {**t, "owner_user_id": 555, "chat_id": -100777, "subscription_id": sub["id"]} for t in tasks1
        ])
        second_half = [*first_half, photo(22, "888", dt)]
        self._fake_album_client(second_half)
        # 用新一轮扫描参数只取未入库的第二部分
        sv2 = {**sv1, "history_cursor": cursors1["history_cursor"]}
        only_new = [m for m in second_half if m.id == 22]
        async def hist_only_new(chat_id, limit=0, offset_id=0):
            for m in only_new:
                yield m
        self.client.get_chat_history = hist_only_new
        tasks2, _ = await src.scan_page(self.client, sv2, live=False)
        await database.save_download_scan(sub["id"], {}, [
            {**t, "owner_user_id": 555, "chat_id": -100777, "subscription_id": sub["id"]} for t in tasks2
        ])
        rows, total = await database.list_download_tasks(555)
        self.assertEqual(total, 3)
        self.assertEqual(len({r["file_path"].rsplit("/", 1)[0] for r in rows}), 1)

    async def test_migration_reunites_previously_split_album_files(self):
        dt = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)
        msgs = [
            video(14016, "999", dt, caption="#cos #小欣奈\n测试标题"),
            photo(14017, "999", dt), photo(14018, "999", dt), photo(14019, "999", dt),
        ]
        self._fake_album_client(msgs)
        sub_id = await database.create_download_subscription(
            555, -100777, title="收藏夹", username="", options={"mode": "history", "folder": "收藏夹"},
            cursors={"history_done": 1},
        )
        paths = [
            ("g:999", "收藏夹/2026-10/#cos #小欣奈 测试标题/14016_movie.mp4", "done", True),
            ("m:14017", "收藏夹/2026-10/消息_14017/14017_photo.jpg", "pending", False),
            ("m:14018", "收藏夹/2026-10/消息_14018/14018_photo.jpg", "done", True),
            ("m:14019", "收藏夹/2026-10/消息_14019/14019_photo.jpg", "pending", False),
        ]
        for idx, (gkey, rel, status, has_file) in enumerate(paths):
            mid = 14016 + idx
            await database.save_download_scan(sub_id, {}, [{
                "owner_user_id": 555, "chat_id": -100777, "message_id": mid, "media_index": 0,
                "media_type": "video" if idx == 0 else "photo", "file_unique_id": f"u-{mid}",
                "file_path": rel, "caption_text": "#cos #小欣奈\n测试标题" if idx == 0 else "",
                "size_bytes": 4096 if idx == 0 else 2048, "published_at": dt.timestamp(),
            }])
            row = await database._fetchone("SELECT id FROM download_tasks WHERE message_id=?", (mid,))
            await database._execute(
                "UPDATE download_tasks SET group_key=?,status=?,layout_version=1 WHERE id=?",
                (gkey, status, row[0]), commit=True,
            )
            await database._execute(
                "UPDATE download_tasks SET group_checked=0, media_group_id='', layout_version=0 WHERE id=?", (row[0],), commit=True
            )
            full = self.download_root / rel
            full.parent.mkdir(parents=True, exist_ok=True)
            if has_file:
                full.write_bytes(b"x" * (4096 if idx == 0 else 2048))
            if status == "pending" and not has_file:
                full.with_name(f".{row[0]}_{full.name}.part").write_bytes(b"x" * 1000)
        self.assertTrue(await migration.needs_migration(555))
        await migration.migrate_owner(self.client, 555)
        self.assertFalse(await migration.needs_migration(555))
        all_rows, _ = await database.list_download_tasks(555, view="all")
        parents = {Path(r["file_path"]).parent.as_posix() for r in all_rows}
        self.assertEqual(len(parents), 1)
        self.assertEqual({r["group_key"] for r in all_rows}, {"g:999"})
        self.assertEqual([r["status"] for r in all_rows], ["done", "pending", "done", "pending"])
        done_row = next(r for r in all_rows if r["message_id"] == 14016)
        self.assertTrue((self.download_root / done_row["file_path"]).is_file())
        p17 = next(r for r in all_rows if r["message_id"] == 14017)
        part = (self.download_root / p17["file_path"]).with_name(f".{p17['id']}_{Path(p17['file_path']).name}.part")
        self.assertTrue(part.is_file())
        self.assertEqual(part.stat().st_size, 1000)
        self.assertFalse((self.download_root / "收藏夹/2026-10/消息_14018").exists())

    async def test_completed_tab_time_column_and_search_filters(self):
        sub_id = await database.create_download_subscription(
            555, -100777, title="电影", username="movies", options={"mode": "history", "folder": "电影"},
            cursors={"history_done": 1},
        )
        d1 = datetime(2026, 12, 5, 9, 30, tzinfo=timezone.utc).timestamp()
        d2 = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc).timestamp()
        for mid, ts, name in [(1, d1, "alpha.mkv"), (2, d2, "beta.mkv")]:
            await database.save_download_scan(sub_id, {}, [{
                "owner_user_id": 555, "chat_id": -100777, "message_id": mid, "media_index": 0,
                "media_type": "video", "file_unique_id": f"f-{mid}",
                "file_path": f"电影/2026-12/#动作/{mid}_{name}", "caption_text": "动作片",
                "size_bytes": 1024, "published_at": ts, "group_published_at": ts,
            }])
        for mid, name in [(1, "alpha.mkv"), (2, "beta.mkv")]:
            rel = f"电影/2026-12/#动作/{mid}_{name}"
            await database._execute(
                "UPDATE download_tasks SET status='done', attempts=1, file_path=?, file_name=? WHERE message_id=?",
                (rel, Path(rel).name, mid), commit=True,
            )
            p = self.download_root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x" * 1024)
        await database.save_download_scan(sub_id, {}, [{
            "owner_user_id": 555, "chat_id": -100777, "message_id": 3, "media_index": 0,
            "media_type": "video", "file_unique_id": "f-3",
            "file_path": "电影/2026-12/#动作/3_pending.mkv", "caption_text": "", "size_bytes": 100,
            "published_at": d2 + 3600, "group_published_at": d2 + 3600,
        }])
        res = await api_downloads.get_tasks(view="records")
        self.assertEqual(res["total"], 2)
        self.assertTrue(all(item["status"] == "done" for item in res["items"]))
        self.assertIn("2026-", res["items"][0]["published_time"])

        filtered = await api_downloads.get_tasks(view="records", q="alpha")
        self.assertEqual(filtered["total"], 1)
        tag_match = await api_downloads.get_tasks(view="records", q="#动作")
        self.assertEqual(tag_match["total"], 2)
        day_str = datetime.fromtimestamp(d1).strftime("%Y-%m-%d")
        by_date = await api_downloads.get_tasks(view="records", date_from=day_str, date_to=day_str)
        self.assertEqual(by_date["total"], 1)

    async def test_focus_page_and_validation_errors(self):
        sub_id = await database.create_download_subscription(
            555, -100777, title="t", username="u", options={"mode": "history", "folder": "t"},
            cursors={"history_done": 1},
        )
        for mid in range(1, 36):
            await database.save_download_scan(sub_id, {}, [{
                "owner_user_id": 555, "chat_id": -100777, "message_id": mid, "media_index": 0,
                "media_type": "document", "file_unique_id": f"k-{mid}",
                "file_path": f"t/2026-12/{mid}.bin", "caption_text": "", "size_bytes": 10,
                "published_at": 1000 + mid, "group_published_at": 1000 + mid,
            }])
            await database._execute("UPDATE download_tasks SET status='done' WHERE message_id=?", (mid,), commit=True)
        target_id = (await database._fetchone("SELECT id FROM download_tasks WHERE message_id=32"))[0]
        res = await api_downloads.get_tasks(view="records", focus_id=target_id, limit=30)
        self.assertEqual(res["focus_page"], 2)
        self.assertTrue(any(item["id"] == target_id for item in res["items"]))

        with self.assertRaises(HTTPException):
            await api_downloads.get_tasks(view="records", date_from="2026-13-01")
        with self.assertRaises(HTTPException):
            await api_downloads.get_tasks(view="records", date_from="2026-12-10", date_to="2026-12-01")

    async def test_all_m_keys_album_reunites_and_converges_without_integrity_error(self):
        dt = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)
        msgs = [
            video(14016, "999", dt, caption="#cos\n合并测试"),
            photo(14017, "999", dt), photo(14018, "999", dt), photo(14019, "999", dt),
        ]
        self._fake_album_client(msgs)
        sub_id = await database.create_download_subscription(
            555, -100777, title="收藏夹", username="", options={"mode": "history", "folder": "收藏夹"},
            cursors={"history_done": 1},
        )
        # 模拟升级数据库已有 m: 目录映射行（触发主键约束冲突的历史原因）
        for idx, mid in enumerate(range(14016, 14020)):
            sub_folder = "#cos 合并测试" if idx == 0 else f"消息_{mid}"
            rel = f"收藏夹/2026-10/{sub_folder}/{mid}_f.jpg"
            await database.save_download_scan(sub_id, {}, [{
                "owner_user_id": 555, "chat_id": -100777, "message_id": mid, "media_index": 0,
                "media_type": "video" if idx == 0 else "photo", "file_unique_id": f"x-{mid}",
                "file_path": rel, "caption_text": "", "size_bytes": 100, "published_at": dt.timestamp(),
            }])
            row = await database._fetchone("SELECT id FROM download_tasks WHERE message_id=?", (mid,))
            await database._execute(
                "UPDATE download_tasks SET group_key=?,group_checked=0,media_group_id='',layout_version=0 WHERE id=?",
                (f"m:{mid}", row[0]), commit=True,
            )
            await database._execute(
                "INSERT OR IGNORE INTO download_message_dirs(owner_user_id,chat_id,message_id,group_key,directory) VALUES (?,?,?,?,?)",
                (555, -100777, mid, f"m:{mid}", f"收藏夹/2026-10/{sub_folder}"), commit=True,
            )
            full = self.download_root / rel
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_bytes(b"x" * 100)
        self.assertTrue(await migration.needs_migration(555))
        await migration.migrate_owner(self.client, 555)
        self.assertFalse(await migration.needs_migration(555))
        rows, _ = await database.list_download_tasks(555, view="all")
        dirs = {Path(r["file_path"]).parent.as_posix() for r in rows}
        self.assertEqual(dirs, {"收藏夹/2026-10/#cos 合并测试"})
        self.assertFalse((self.download_root / "收藏夹/2026-10/消息_14017").exists())

    async def test_nearby_standalone_and_empty_gkey_converge(self):
        dt = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)
        album = [video(50, "123", dt, caption="#合集"), photo(51, "123", dt)]
        standalone = photo(55, None, dt + timedelta(seconds=5))  # 5 秒后的普通独立图片，无 media_group_id
        self._fake_album_client([*album, standalone])
        sub_id = await database.create_download_subscription(
            555, -100777, title="t", username="u", options={"mode": "history", "folder": "t"},
            cursors={"history_done": 1},
        )
        for m in [*album, standalone]:
            await database.save_download_scan(sub_id, {}, [{
                "owner_user_id": 555, "chat_id": -100777, "message_id": m.id, "media_index": 0,
                "media_type": "photo", "file_unique_id": f"s-{m.id}",
                "file_path": f"t/2026-10/{m.id}.jpg", "caption_text": "", "size_bytes": 100,
                "published_at": dt.timestamp(),
            }])
        await database._execute("UPDATE download_tasks SET group_key='m:'||message_id, layout_version=0 WHERE 1", commit=True)
        self.assertTrue(await migration.needs_migration(555))
        await migration.migrate_owner(self.client, 555)
        self.assertFalse(await migration.needs_migration(555))
        # 再跑一次确认幂等且不再触发
        await migration.migrate_owner(self.client, 555)
        self.assertFalse(await migration.needs_migration(555))
        rows, _ = await database.list_download_tasks(555, view="all")
        by_mid = {r["message_id"]: r for r in rows}
        self.assertEqual(by_mid[50]["group_key"], "g:123")
        self.assertEqual(by_mid[51]["group_key"], "g:123")
        self.assertEqual(by_mid[55]["group_key"], "m:55")
        self.assertNotEqual(by_mid[55]["file_path"].split("/")[-2], by_mid[50]["file_path"].split("/")[-2])
