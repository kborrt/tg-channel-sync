import asyncio
import hashlib
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sync_worker.downloads import files


CHUNK = files.CHUNK_SIZE


class FakeClient:
    def __init__(self, data: bytes):
        self.data = data
        self.offsets = []

    async def stream_media(self, media, offset=0):
        self.offsets.append(offset)
        position = offset * CHUNK
        while position < len(self.data):
            yield self.data[position:position + CHUNK]
            position += CHUNK


class DownloadFileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.temp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(files, "app_paths", SimpleNamespace(download_dir=lambda: self.temp)))
        self.addCleanup(self.stack.close)

    def task(self, data: bytes, **overrides):
        values = {
            "id": 7,
            "media_type": "document",
            "file_unique_id": "media-uid",
            "size_bytes": len(data),
            "downloaded_bytes": 0,
            "file_path": "资源频道/2026-12/10001_文件.bin",
            "caption_text": "资源说明",
            "publish_hash": "",
        }
        values.update(overrides)
        return values

    def message(self, data: bytes):
        return SimpleNamespace(document=SimpleNamespace(
            file_unique_id="media-uid",
            file_size=len(data),
        ))

    async def test_stalled_stream_saves_aligned_checkpoint_and_resumes(self):
        data = b"A" * CHUNK + b"B" * CHUNK + b"end"
        checkpoints = []
        closed = []

        class StalledClient:
            async def stream_media(self, message, offset=0):
                try:
                    yield data[:CHUNK]
                    await asyncio.sleep(10)
                finally:
                    closed.append(True)

        with patch.object(files, "STREAM_IDLE_TIMEOUT", 0.02):
            with self.assertRaises(files.DownloadStreamError):
                await files.download_file(
                    StalledClient(), self.message(data), self.task(data),
                    checkpoint=lambda size, path, digest: checkpoints.append(size),
                    progress=lambda size: None,
                )
        self.assertEqual(checkpoints[-1], CHUNK)
        self.assertTrue(closed)
        client = FakeClient(data)
        result = await files.download_file(
            client, self.message(data), self.task(data, downloaded_bytes=checkpoints[-1]),
            checkpoint=AsyncMock(), progress=lambda size: None,
        )
        self.assertEqual(client.offsets, [1])
        self.assertEqual((self.temp / result).read_bytes(), data)

    async def test_early_eof_saves_checkpoint(self):
        data = b"A" * CHUNK + b"B" * CHUNK
        checkpoints = []
        with self.assertRaises(files.DownloadStreamError):
            await files.download_file(
                FakeClient(data[:CHUNK]), self.message(data), self.task(data),
                checkpoint=lambda size, path, digest: checkpoints.append(size),
                progress=lambda size: None,
            )
        self.assertEqual(checkpoints[-1], CHUNK)

    async def test_downloads_media_and_writes_caption(self):
        data = b"first" + b"second" * 300
        checkpoints = []
        client = FakeClient(data)
        result = await files.download_file(
            client,
            self.message(data),
            self.task(data),
            checkpoint=lambda size, path, digest: checkpoints.append((size, path, digest)),
            progress=lambda size: None,
        )
        target = self.temp / "资源频道" / "2026-12" / "10001_文件.bin"
        self.assertEqual(result, "资源频道/2026-12/10001_文件.bin")
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual((target.with_suffix(".txt")).read_text(encoding="utf-8"), "资源说明")
        self.assertFalse((target.parent / f".7_{target.name}.part").exists())
        self.assertEqual(client.offsets, [0])
        self.assertEqual(checkpoints[-1], (len(data), result, hashlib.sha256(data).hexdigest()))

    async def test_resume_from_checkpoint_and_verify_identity(self):
        data = b"A" * CHUNK + b"B" * 100
        part = self.temp / "资源频道" / "2026-12" / ".7_10001_文件.bin.part"
        part.parent.mkdir(parents=True)
        part.write_bytes(b"A" * CHUNK)
        checkpoints = []
        client = FakeClient(data)
        result = await files.download_file(
            client,
            self.message(data),
            self.task(data, downloaded_bytes=CHUNK),
            checkpoint=lambda size, path, digest: checkpoints.append((size, path, digest)),
            progress=lambda size: None,
        )
        target = part.with_name("10001_文件.bin")
        self.assertEqual(result, "资源频道/2026-12/10001_文件.bin")
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(client.offsets, [1])
        self.assertEqual(checkpoints[-1], (len(data), result, hashlib.sha256(data).hexdigest()))

    async def test_publishes_complete_part_after_crash(self):
        data = b"complete-file"
        part = self.temp / "资源频道" / "2026-12" / ".7_10001_文件.bin.part"
        part.parent.mkdir(parents=True)
        part.write_bytes(data)
        task = self.task(data, downloaded_bytes=len(data), publish_hash=hashlib.sha256(data).hexdigest())
        result = await files.download_file(
            FakeClient(b""),
            self.message(data),
            task,
            checkpoint=AsyncMock(),
            progress=lambda size: None,
        )
        self.assertEqual(result, "资源频道/2026-12/10001_文件.bin")
        self.assertEqual(part.with_name("10001_文件.bin").read_bytes(), data)

    async def test_existing_matching_file_is_recovered_without_download(self):
        data = b"already-published"
        target = self.temp / "资源频道" / "2026-12" / "10001_文件.bin"
        target.parent.mkdir(parents=True)
        target.write_bytes(data)
        client = FakeClient(b"should-not-stream")
        result = await files.download_file(
            client,
            self.message(data),
            self.task(data, publish_hash=hashlib.sha256(data).hexdigest()),
            checkpoint=AsyncMock(),
            progress=lambda size: None,
        )
        self.assertEqual(result, "资源频道/2026-12/10001_文件.bin")
        self.assertEqual(client.offsets, [])

    async def test_matching_size_without_hash_is_recovered_in_place(self):
        data = b"published-but-hash-missing"
        target = self.temp / "资源频道" / "2026-12" / "10001_文件.bin"
        target.parent.mkdir(parents=True)
        target.write_bytes(data)
        client = FakeClient(data)
        result = await files.download_file(
            client,
            self.message(data),
            self.task(data),
            checkpoint=AsyncMock(),
            progress=lambda size: None,
        )
        self.assertEqual(result, "资源频道/2026-12/10001_文件.bin")
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual((self.temp / result).read_bytes(), data)
        self.assertEqual(client.offsets, [0])

    async def test_retry_overwrites_own_previous_file_without_renaming(self):
        data = b"remote-data"
        target = self.temp / "资源频道" / "2026-12" / "10001_文件.bin"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"user-file!")
        result = await files.download_file(
            FakeClient(data),
            self.message(data),
            self.task(data),
            checkpoint=AsyncMock(),
            progress=lambda size: None,
        )
        self.assertEqual(result, "资源频道/2026-12/10001_文件.bin")
        self.assertEqual(target.read_bytes(), data)

    async def test_media_identity_must_match(self):
        data = b"remote-data"
        with self.assertRaises(ValueError):
            await files.download_file(
                FakeClient(data),
                self.message(data),
                self.task(data, file_unique_id="different"),
                checkpoint=AsyncMock(),
                progress=lambda size: None,
            )

    async def test_path_traversal_is_rejected(self):
        data = b"remote-data"
        with self.assertRaises(ValueError):
            await files.download_file(
                FakeClient(data),
                self.message(data),
                self.task(data, file_path="../outside.bin"),
                checkpoint=AsyncMock(),
                progress=lambda size: None,
            )

    async def test_low_disk_space_stops_download(self):
        data = b"A" * CHUNK + b"B"
        part = self.temp / "资源频道" / "2026-12" / ".7_10001_文件.bin.part"
        part.parent.mkdir(parents=True)
        part.write_bytes(b"A" * 1024)
        with (
            patch.object(files, "CHECKPOINT_BYTES", 1024),
            patch.object(files.shutil, "disk_usage", side_effect=[
                SimpleNamespace(free=1000),
                SimpleNamespace(free=10),
            ]),
        ):
            with self.assertRaises(OSError) as raised:
                await files.download_file(
                    FakeClient(data),
                    self.message(data),
                    self.task(data, downloaded_bytes=CHUNK),
                    checkpoint=AsyncMock(),
                    progress=lambda size: None,
                    min_free_bytes=100,
                )
        self.assertEqual(raised.exception.errno, 28)
        self.assertTrue(part.exists())
        self.assertEqual(part.read_bytes(), b"A" * CHUNK)


class DownloadPathTests(unittest.TestCase):
    def test_sanitize_name_removes_traversal_and_invalid_characters(self):
        self.assertEqual(files.sanitize_name("../movie: name?.mkv", "file").lstrip("_"), "movie_ name_.mkv")
        self.assertEqual(files.sanitize_name("  ..  ", "10001"), "10001")

    def test_ensure_download_dir_creates_native_directory(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(files, "app_paths", SimpleNamespace(download_dir=lambda: Path(temp) / "download")):
            root = files.ensure_download_dir()
            self.assertTrue(root.is_dir())

    def test_ensure_download_dir_requires_mount_when_configured(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(files.os.environ, {"TG_SYNC_REQUIRE_DOWNLOAD_MOUNT": "1"}), patch.object(files, "app_paths", SimpleNamespace(download_dir=lambda: Path(temp) / "download")), patch.object(files, "_mount_points", return_value={str(Path(temp) / "download")}):
            self.assertEqual(files.ensure_download_dir(), Path(temp) / "download")


if __name__ == "__main__":
    unittest.main()
