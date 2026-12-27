import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from pyrogram import enums

from sync_worker.downloads import source


def message(message_id, *, media=None, media_type="document", text="", date=None, chat_id=None, chat_type="private", outgoing=False):
    values = {
        "id": message_id,
        "empty": False,
        "service": False,
        "date": date or datetime(2026, 12, 17, tzinfo=timezone.utc),
        "outgoing": outgoing,
    }
    if chat_id is not None:
        values["chat"] = SimpleNamespace(id=chat_id, type=chat_type)
    for kind in source.MEDIA_TYPES:
        values[kind] = media if kind == media_type else None
    values["text"] = text
    values["caption"] = text
    return SimpleNamespace(**values)


def media(file_size=1234, file_name="movie.mkv", unique="media-1"):
    return SimpleNamespace(file_size=file_size, file_name=file_name, file_unique_id=unique)


class FakeTelegram:
    """Mimic Pyrofork's GetHistory pagination: offset_id is an exclusive upper bound."""

    def __init__(self, all_messages, chats=None):
        self.all_messages = sorted(all_messages, key=lambda item: item.id, reverse=True)
        self.chats = chats or {}
        self.calls = []
        self.me = SimpleNamespace(id=999)
        self.is_initialized = True

    async def get_chat(self, reference):
        return self.chats[reference]

    async def get_chat_history(self, chat_id, limit=0, offset_id=0):
        self.calls.append((chat_id, limit, offset_id))
        candidates = [
            item for item in self.all_messages
            if offset_id == 0 or item.id < offset_id
        ]
        for item in candidates[:limit or None]:
            yield item


class ResolveSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolves_public_link_and_latest_message(self):
        chat = SimpleNamespace(id=-100123, type="channel", title="资源频道", username="resources")
        client = FakeTelegram([message(45)], {"@resources": chat})
        result = await source.resolve_source(client, "https://t.me/resources/45")
        self.assertEqual(
            result,
            {"chat_id": -100123, "title": "资源频道", "username": "resources", "source_type": "channel", "latest_id": 45},
        )

    async def test_private_channel_and_permission_checks(self):
        private = SimpleNamespace(id=-100456, type="channel", title="私人频道", username="")
        client = FakeTelegram([message(88)], {-100456: private})
        result = await source.resolve_source(client, "-100456")
        self.assertEqual(result["latest_id"], 88)
        with self.assertRaises(ValueError):
            await source.resolve_source(FakeTelegram([]), "-100789")

    async def test_rejects_non_channel(self):
        client = FakeTelegram(
            [], {"private": SimpleNamespace(id=123, type="private", username="private")}
        )
        with self.assertRaises(ValueError):
            await source.resolve_source(client, "@private")

    async def test_resolves_saved_messages_with_owner_id(self):
        client = FakeTelegram([message(77, chat_id=999)])
        result = await source.resolve_source(client, "", "saved")
        self.assertEqual(result, {
            "chat_id": 999, "title": "收藏夹", "username": "",
            "source_type": "saved", "latest_id": 77,
        })
        client.me = None
        with self.assertRaises(ValueError):
            await source.resolve_source(client, "", "saved")

    async def test_resolves_private_user_and_bot(self):
        friend = SimpleNamespace(id=12345, type="private", first_name="小明", username="friend", title=None)
        bot_chat = SimpleNamespace(
            id=67890, type=enums.ChatType.BOT, first_name="BotBot", username="helper_bot", title=None
        )
        client = FakeTelegram([message(12, chat_id=12345)], {
            12345: friend, 67890: bot_chat, "@helper_bot": bot_chat,
        })
        by_id = await source.resolve_source(client, "12345", "private")
        self.assertEqual(by_id["chat_id"], 12345)
        self.assertEqual(by_id["title"], "小明")
        self.assertEqual(by_id["source_type"], "private")
        self.assertEqual(by_id["latest_id"], 12)

        by_link = await source.resolve_source(client, "https://t.me/helper_bot", "private")
        self.assertEqual(by_link["chat_id"], 67890)
        self.assertEqual(by_link["title"], "BotBot")
        self.assertEqual(by_link["username"], "helper_bot")
        by_id_bot = await source.resolve_source(client, "67890", "private")
        self.assertEqual(by_id_bot["chat_id"], 67890)
        self.assertEqual(by_id_bot["source_type"], "private")

    async def test_rejects_invalid_private_sources(self):
        channel = SimpleNamespace(id=-100999, type="channel", title="频道", username="chan")
        group = SimpleNamespace(id=-555, type="group", title="普通群", username=None)
        client = FakeTelegram([], {
            999: SimpleNamespace(id=999, type="private", first_name="我", username=None),
            -100999: channel,
            -555: group,
        })
        with self.assertRaisesRegex(ValueError, "收藏夹"):
            await source.resolve_source(client, "999", "private")
        with self.assertRaises(ValueError):
            await source.resolve_source(client, "-100999", "private")
        with self.assertRaises(ValueError):
            await source.resolve_source(client, "-555", "private")
        with self.assertRaises(ValueError):
            await source.resolve_source(client, "!!!bad!!!", "private")
        with self.assertRaises(ValueError):
            await source.resolve_source(client, "@missing", "private")
        client.me = None
        with self.assertRaises(ValueError):
            await source.resolve_source(client, "12345", "private")


class ScanPageTests(unittest.IsolatedAsyncioTestCase):
    def subscription(self, **overrides):
        values = {
            "chat_id": -100123,
            "title": "资源频道",
            "username": "resources",
            "folder": "资源频道",
            "mode": "both",
            "history": "recent",
            "start_id": 0,
            "end_id": 0,
            "media_types": ["photo", "video", "document"],
            "include_extensions": [],
            "exclude_extensions": [],
            "min_bytes": 0,
            "max_bytes": 0,
            "save_caption": True,
            "history_cursor": 0,
            "history_done": 0,
            "live_cursor": 0,
        }
        values.update(overrides)
        return values

    async def test_recent_history_scans_latest_page_only(self):
        client = FakeTelegram([
            message(103, media=media()),
            message(102, media=media(file_name="song.mp3"), media_type="audio"),
            message(101, media=media(file_name="song.mp3"), media_type="document"),
        ])
        tasks, cursors = await source.scan_page(client, self.subscription(), live=False)
        self.assertEqual([task["message_id"] for task in tasks], [101, 103])
        self.assertEqual(cursors, {"history_cursor": 0, "history_done": 1})
        self.assertEqual(tasks[1]["file_path"], "资源频道/2026-12/103_movie_4.mkv")

    async def test_filters_extension_and_size(self):
        first = message(201, media=media(file_name="video.mp4"))
        second = message(202, media=media(file_size=5, file_name="tiny.zip"))
        third = message(203, media=media(file_name="movie.mkv"))
        subscription = self.subscription(include_extensions=["mkv"], min_bytes=10)
        tasks, _ = await source.scan_page(
            FakeTelegram([third, second, first]), subscription, live=False
        )
        self.assertEqual([task["message_id"] for task in tasks], [203])

    async def test_unknown_media_size_is_failed(self):
        tasks, _ = await source.scan_page(
            FakeTelegram([message(301, media=media(file_size=0))]),
            self.subscription(),
            live=False,
        )
        self.assertEqual(tasks[0]["status"], "failed")
        self.assertIn("文件大小", tasks[0]["error"])

    async def test_media_index_is_stable_regardless_of_set_order(self):
        item = SimpleNamespace(
            id=50, empty=False, service=False,
            date=datetime(2026, 12, 17, tzinfo=timezone.utc),
            photo=media(100, "a.jpg"), document=None, video=media(200, "b.mp4"),
            audio=None, animation=None, voice=None, sticker=None,
            caption="说明", text=None,
        )
        tasks, _ = await source.scan_page(FakeTelegram([item]), self.subscription(), live=False)
        self.assertEqual([task["media_type"] for task in tasks], ["photo", "video"])
        self.assertEqual([task["media_index"] for task in tasks], [0, 1])

    async def test_caption_contains_origin_and_link(self):
        tasks, _ = await source.scan_page(
            FakeTelegram([message(401, media=media(), text="资源说明")]),
            self.subscription(),
            live=False,
        )
        self.assertIn("消息链接: https://t.me/resources/401", tasks[0]["caption_text"])
        self.assertIn("资源说明", tasks[0]["caption_text"])

    async def test_private_chat_scans_both_directions_and_writes_tg_link(self):
        items = [
            message(12, media=media(), text="对方发的", chat_id=12345, outgoing=False),
            message(11, media=media(file_name="mine.zip"), text="我发的", chat_id=12345, outgoing=True),
            message(10, media=media(file_name="other.mkv"), chat_id=55555),
        ]
        subscription = self.subscription(
            chat_id=12345, title="小明", username="friend", folder="小明",
            source_type="private", media_types=["document"],
        )
        tasks, cursors = await source.scan_page(FakeTelegram(items), subscription, live=False)
        self.assertEqual([t["message_id"] for t in tasks], [11, 12])
        self.assertEqual(cursors, {"history_cursor": 0, "history_done": 1})
        self.assertIn("私聊: 小明", tasks[0]["caption_text"])
        self.assertIn("消息链接: https://t.me/friend/11", tasks[0]["caption_text"])

        no_username = {**subscription, "username": ""}
        tasks, _ = await source.scan_page(FakeTelegram(items), no_username, live=False)
        self.assertIn("消息链接: tg://openmessage?user_id=12345&message_id=11", tasks[0]["caption_text"])

    async def test_saved_messages_caption_and_tg_link(self):
        subscription = self.subscription(
            chat_id=999, title="收藏夹", username="", folder="收藏夹",
            source_type="saved", media_types=["document"],
        )
        tasks, _ = await source.scan_page(
            FakeTelegram([message(8, media=media(), text="收藏说明", chat_id=999)]),
            subscription, live=False,
        )
        self.assertEqual(len(tasks), 1)
        self.assertIn("来源: 收藏夹", tasks[0]["caption_text"])
        self.assertIn("消息链接: https://t.me/c/999/8", tasks[0]["caption_text"])

    async def test_live_scan_keeps_both_directions_and_skips_other_chats(self):
        items = [
            message(30, media=media(), chat_id=12345, outgoing=True),
            message(29, media=media(), chat_id=12345, outgoing=False),
            message(28, media=media(), chat_id=999),
            message(27, media=media(), chat_id=12345),
        ]
        subscription = self.subscription(
            chat_id=12345, source_type="private", mode="realtime", live_cursor=20,
        )
        tasks, cursors = await source.scan_page(FakeTelegram(items), subscription, live=True)
        self.assertEqual([t["message_id"] for t in tasks], [27, 29, 30])
        self.assertEqual(cursors, {"live_cursor": 30})

    async def test_private_range_history_paging_and_deleted_gaps(self):
        all_messages = [
            message(mid, media=media(), chat_id=12345, outgoing=(mid % 2 == 0))
            for mid in range(100, 180)
        ]
        subscription = self.subscription(
            chat_id=12345, source_type="private", history="range",
            start_id=110, end_id=165, history_cursor=0, history_done=0,
        )
        collected = []
        for _ in range(10):
            tasks, cursors = await source.scan_page(
                FakeTelegram(all_messages), subscription, live=False
            )
            collected.extend(task["message_id"] for task in tasks)
            subscription.update(cursors)
            if cursors["history_done"]:
                break
        self.assertEqual(collected, list(range(110, 166)))

    async def test_all_history_paging_and_resume_without_duplicates(self):
        all_messages = [message(mid, media=media()) for mid in range(1, 256)]
        subscription = self.subscription(history="all", history_cursor=0)
        collected = []
        for _ in range(10):
            tasks, cursors = await source.scan_page(
                FakeTelegram(all_messages), subscription, live=False
            )
            collected.extend(task["message_id"] for task in tasks)
            subscription.update(cursors)
            if cursors["history_done"]:
                break
        self.assertEqual(sorted(collected), list(range(1, 256)))

    async def test_range_history_without_end_id_uses_latest_message(self):
        client = FakeTelegram([message(mid, media=media()) for mid in range(100, 110)])
        subscription = self.subscription(history="range", start_id=104, end_id=0, history_cursor=0)
        tasks, cursors = await source.scan_page(client, subscription, live=False)
        self.assertEqual([task["message_id"] for task in tasks], list(range(104, 110)))
        self.assertEqual(cursors, {"history_cursor": 100, "history_done": 1})

    async def test_range_history_stops_at_start(self):
        client = FakeTelegram([message(mid, media=media()) for mid in range(200, 208)])
        subscription = self.subscription(history="range", start_id=204, end_id=206, history_cursor=0)
        tasks, cursors = await source.scan_page(client, subscription, live=False)
        self.assertEqual([task["message_id"] for task in tasks], [204, 205, 206])
        self.assertEqual(cursors, {"history_cursor": 200, "history_done": 1})

    async def test_live_reads_backlog_immediately_and_only_newer_than_cursor(self):
        client = FakeTelegram([message(mid, media=media()) for mid in range(1, 306)])
        subscription = self.subscription(mode="realtime", live_cursor=300)
        tasks, cursors = await source.scan_page(client, subscription, live=True)
        self.assertEqual([task["message_id"] for task in tasks], [301, 302, 303, 304, 305])
        self.assertEqual(cursors, {"live_cursor": 305})

    async def test_live_handles_multi_page_backlog_in_one_pass(self):
        client = FakeTelegram([message(mid, media=media()) for mid in range(1, 451)])
        subscription = self.subscription(mode="realtime", live_cursor=100)
        tasks, cursors = await source.scan_page(client, subscription, live=True)
        self.assertEqual([task["message_id"] for task in tasks], list(range(101, 451)))
        self.assertEqual(cursors, {"live_cursor": 450})

    async def test_live_without_new_messages_does_not_move_cursor(self):
        client = FakeTelegram([message(100), message(99)])
        tasks, cursors = await source.scan_page(
            client, self.subscription(mode="realtime", live_cursor=100), live=True
        )
        self.assertEqual(tasks, [])
        self.assertEqual(cursors, {"live_cursor": 100})


if __name__ == "__main__":
    unittest.main()
