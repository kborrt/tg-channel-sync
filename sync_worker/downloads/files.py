from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import app_paths


CHUNK_SIZE = 1024 * 1024
CHECKPOINT_INTERVAL_SECONDS = 5.0
CHECKPOINT_BYTES = 32 * CHUNK_SIZE
STREAM_IDLE_TIMEOUT = 120
MAX_NAME_BYTES = 180
INVALID_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
BOOLEAN_TRUE = {"1", "true", "yes", "on"}


class DownloadStreamError(OSError):
    pass


def sanitize_name(value: str, fallback: str) -> str:
    cleaned = INVALID_NAME_CHARS.sub("_", str(value or "")).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or cleaned in {".", ".."}:
        cleaned = sanitize_name(fallback, "file")
    while len(cleaned.encode("utf-8")) > MAX_NAME_BYTES:
        cleaned = cleaned[:-1]
    return cleaned or "file"


def _caption_path(target: Path) -> Path:
    if target.suffix.lower() == ".txt":
        return target.with_name(target.name + ".caption.txt")
    return target.with_suffix(".txt")


def allocate_relative_path(relative_text: str) -> str:
    root = ensure_download_dir()
    target = _safe_target(root, relative_text)
    if not target.exists() and not _caption_path(target).exists():
        return target.relative_to(root).as_posix()
    original = target
    sequence = 1
    while target.exists() or _caption_path(target).exists():
        target = original.with_name(f"{original.stem}-{sequence}{original.suffix}")
        sequence += 1
    return target.relative_to(root).as_posix()


def _mount_points() -> set[str]:
    mount_info = Path("/proc/self/mountinfo")
    if not mount_info.is_file():
        return set()
    points = set()
    for line in mount_info.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        points.add(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), fields[4]))
    return points


def ensure_download_dir() -> Path:
    root = Path(app_paths.download_dir())
    requirement = os.getenv("TG_SYNC_REQUIRE_DOWNLOAD_MOUNT", "").strip().lower()
    if requirement in BOOLEAN_TRUE and str(root) not in _mount_points():
        raise RuntimeError("下载目录必须是独立的持久化挂载")
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError("下载目录不可用")
    probe = root / f".download-write-test-{os.getpid()}-{uuid.uuid4().hex}"
    try:
        with probe.open("xb") as file_object:
            file_object.write(b"ok")
    finally:
        probe.unlink(missing_ok=True)
    return root


def _check_media_identity(message: Any, task: dict[str, Any]) -> None:
    media = getattr(message, str(task.get("media_type") or ""), None)
    if media is None:
        raise ValueError(f"消息缺少 {task.get('media_type')} 媒体")
    expected_uid = str(task.get("file_unique_id") or "").strip()
    actual_uid = str(getattr(media, "file_unique_id", "") or "").strip()
    if expected_uid and actual_uid != expected_uid:
        raise ValueError("重新获取的媒体身份不一致")
    expected_size = int(task.get("size_bytes") or 0)
    actual_size = int(getattr(media, "file_size", 0) or 0)
    if expected_size <= 0:
        raise ValueError("下载任务缺少有效文件大小")
    if actual_size and actual_size != expected_size:
        raise ValueError("重新获取的媒体大小不一致")


def _safe_target(root: Path, relative_text: str) -> Path:
    value = str(relative_text or "").replace("\\", "/").strip("/")
    relative = Path(value)
    if not value or relative.is_absolute() or ".." in relative.parts:
        raise ValueError("下载路径越界")
    root_resolved = root.resolve()
    target = root_resolved / relative
    current = root_resolved
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("下载路径包含符号链接")
    if not target.resolve(strict=False).is_relative_to(root_resolved):
        raise ValueError("下载路径越界")
    return target


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file_object:
        while True:
            block = file_object.read(CHUNK_SIZE)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


async def _matches_file(path: Path, size_bytes: int, sha256_hex: str) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    if path.stat().st_size != size_bytes:
        return False
    if not sha256_hex:
        return False
    return await asyncio.to_thread(_file_hash, path) == sha256_hex


def _assert_free_space(root: Path, min_free_bytes: int) -> None:
    if shutil.disk_usage(root).free < min_free_bytes:
        raise OSError(errno.ENOSPC, "下载目录剩余空间不足")


def _write_caption_sync(caption_path: Path, caption_text: str) -> None:
    if caption_path.is_symlink():
        raise FileExistsError(f"说明文件不能是符号链接: {caption_path.name}")
    temporary = caption_path.with_name(f".{caption_path.name}.{uuid.uuid4().hex}.part")
    with temporary.open("w", encoding="utf-8", newline="") as file_object:
        file_object.write(caption_text)
    os.replace(temporary, caption_path)


async def _write_caption(target: Path, caption_text: str) -> None:
    if caption_text:
        await asyncio.to_thread(_write_caption_sync, _caption_path(target), caption_text)


async def _publish(part_path: Path, target: Path, caption_text: str) -> None:
    os.replace(part_path, target)
    await _write_caption(target, caption_text)


async def download_file(
    client: Any,
    message: Any,
    task: dict[str, Any],
    *,
    checkpoint: Callable[[int, str, str], Any],
    progress: Callable[[int], None],
    min_free_bytes: int = 0,
) -> str:
    _check_media_identity(message, task)
    root = ensure_download_dir()
    _assert_free_space(root, min_free_bytes)
    expected_size = int(task["size_bytes"])
    sha256_expected = str(task.get("publish_hash") or "").strip()
    caption_text = str(task.get("caption_text") or "")

    target = _safe_target(root, str(task.get("file_path") or ""))
    base_name = f"{int(task.get('id') or 0)}_{target.name}"
    part_path = target.with_name(f".{base_name}.part")
    if part_path.is_symlink():
        raise ValueError("断点文件不能是符号链接")

    if not part_path.exists() and await _matches_file(target, expected_size, sha256_expected):
        await _write_caption(target, caption_text)
        return target.relative_to(root).as_posix()
    part_size = part_path.stat().st_size if part_path.exists() else 0
    if part_size > expected_size:
        part_path.unlink(missing_ok=True)
        part_size = 0

    if part_size == expected_size and sha256_expected:
        if await _matches_file(part_path, expected_size, sha256_expected):
            relative_text = target.relative_to(root).as_posix()
            await _notify(checkpoint, expected_size, relative_text, sha256_expected)
            await _publish(part_path, target, caption_text)
            return relative_text
        part_path.unlink(missing_ok=True)
        part_size = 0

    downloaded = (min(part_size, int(task.get("downloaded_bytes") or 0)) // CHUNK_SIZE) * CHUNK_SIZE
    if part_size:
        with part_path.open("r+b") as file_object:
            file_object.truncate(downloaded)
    else:
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.touch()

    last_checkpoint_time = time.monotonic()
    bytes_since_checkpoint = 0
    progress(downloaded)
    relative_text = target.relative_to(root).as_posix()

    stream = client.stream_media(message, offset=downloaded // CHUNK_SIZE).__aiter__()
    try:
        with part_path.open("r+b") as file_object:
            file_object.seek(downloaded)
            try:
                while downloaded < expected_size:
                    try:
                        chunk = await asyncio.wait_for(anext(stream), STREAM_IDLE_TIMEOUT)
                    except StopAsyncIteration:
                        raise DownloadStreamError(f"媒体下载数据不完整: {downloaded}/{expected_size}") from None
                    except asyncio.TimeoutError as exc:
                        raise DownloadStreamError(f"媒体流 {STREAM_IDLE_TIMEOUT} 秒无进度") from exc
                    if not chunk:
                        raise DownloadStreamError("媒体流返回空数据块")
                    if downloaded + len(chunk) > expected_size:
                        raise ValueError("媒体流大小超过任务记录")
                    file_object.write(chunk)
                    downloaded += len(chunk)
                    bytes_since_checkpoint += len(chunk)
                    progress(downloaded)
                    now = time.monotonic()
                    if bytes_since_checkpoint >= CHECKPOINT_BYTES or now - last_checkpoint_time >= CHECKPOINT_INTERVAL_SECONDS:
                        file_object.flush()
                        await asyncio.to_thread(os.fsync, file_object.fileno())
                        _assert_free_space(root, min_free_bytes)
                        await _notify(checkpoint, (downloaded // CHUNK_SIZE) * CHUNK_SIZE, relative_text, "")
                        last_checkpoint_time = now
                        bytes_since_checkpoint = 0
                file_object.flush()
                await asyncio.to_thread(os.fsync, file_object.fileno())
            except BaseException:
                file_object.flush()
                await asyncio.to_thread(os.fsync, file_object.fileno())
                await _notify(checkpoint, (downloaded // CHUNK_SIZE) * CHUNK_SIZE, relative_text, "")
                raise
    finally:
        close = getattr(stream, "aclose", None)
        if close:
            await close()

    final_hash = await asyncio.to_thread(_file_hash, part_path)
    await _notify(checkpoint, downloaded, relative_text, final_hash)
    await _publish(part_path, target, caption_text)
    return relative_text


async def _notify(callback: Callable[..., Any], *args: Any) -> None:
    result = callback(*args)
    if hasattr(result, "__await__"):
        await result
