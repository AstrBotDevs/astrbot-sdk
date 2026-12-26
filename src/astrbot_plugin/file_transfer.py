"""File handoff and fallback streaming shared by the Host and Runner."""

from __future__ import annotations

import asyncio
import errno
import os
import re
import stat
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO

from .errors import InvalidRequest

WEB_FILE_LIMIT = 50 * 1024 * 1024
TransferDirectory = Callable[[], Path | None]


def transfer_directory() -> Path | None:
    """Only the local launcher can opt a Runner into file handoff."""
    root = os.environ.get("ASTRBOT_SDK_TRANSFER_DIR")
    return Path(root) if root and Path(root).is_absolute() else None


async def _run_transfer(operation: Callable, *args: object) -> None:
    """Finish pending file I/O before cancellation can release its files."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        with suppress(Exception):
            await task
        raise


def _write_file(source: BinaryIO | bytes, target: Path, size: int) -> None:
    """Create a private file without following links or exceeding a reservation."""
    if size < 0:
        raise InvalidRequest("invalid file size")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(target, flags, 0o600), "wb") as writer:
        if isinstance(source, bytes):
            if len(source) != size:
                raise InvalidRequest("unexpected file size")
            writer.write(source)
            return
        remaining = size
        while remaining:
            chunk = source.read(min(remaining, 512 * 1024))
            if not chunk:
                raise InvalidRequest("file shrank during transfer")
            writer.write(chunk)
            remaining -= len(chunk)
        if source.read(1):
            raise InvalidRequest("file grew during transfer")


async def snapshot_file(source: BinaryIO, target: Path, size: int) -> None:
    """Copy an exact byte count off the event loop before releasing the source.

    Args:
        source: Open reader owned and validated by the caller.
        target: New private staging path. The caller cleans up failed copies.
        size: Number of bytes reserved against the receiver's quota.
    """
    await _run_transfer(_write_file, source, target, size)


class FileTicket:
    """A single Host-chosen name under the current Runner's private directory."""

    def __init__(self, directory: Path, name: str) -> None:
        """Resolve a ticket without accepting a path from either peer.

        Args:
            directory: Trusted local directory supplied by the process launcher.
            name: Basename selected by the Host.

        Raises:
            InvalidRequest: The supplied name is not a ticket.
        """
        if not isinstance(name, str) or not re.fullmatch(r"[a-f0-9]{32}\.part", name):
            raise InvalidRequest("invalid file transfer ticket")
        self.path = directory / name

    @classmethod
    def issue(cls, directory: Path) -> FileTicket:
        """Reserve a new name without touching disk for ordinary web requests."""
        return cls(directory, f"{uuid.uuid4().hex}.part")

    def discard(self) -> None:
        """Reclaim the ticket on expiry, abort or disconnect."""
        self.path.unlink(missing_ok=True)

    def _write(self, source: Path | bytes, size: int) -> None:
        if isinstance(source, Path):
            with source.open("rb") as reader:
                _write_file(reader, self.path, size)
        else:
            _write_file(source, self.path, size)

    async def write(self, source: Path | bytes, size: int) -> None:
        """Publish an upload, download or file response without moving the original.

        Args:
            source: Local file or bytes owned by the sender.
            size: Expected number of bytes.
        """
        try:
            await _run_transfer(self._write, source, size)
        except FileExistsError:
            raise
        except BaseException:
            self.discard()
            raise

    def open(self, limit: int, *, consume: bool = False) -> BinaryIO:
        """Open a regular file, rejecting links and replaced directory entries.

        Args:
            limit: Maximum size authorized by the receiving service.
            consume: Remove the name once opened, including on a client disconnect.

        Returns:
            A reader pinned to the validated file, owned by the caller.

        Raises:
            InvalidRequest: The ticket is missing, unsafe or too large.
        """
        try:
            expected = self.path.lstat()
            if not stat.S_ISREG(expected.st_mode) or expected.st_nlink != 1:
                raise InvalidRequest("invalid file handoff")
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            if consume and os.name == "nt":
                flags |= os.O_TEMPORARY
            handle = os.fdopen(
                os.open(self.path, flags | getattr(os, "O_BINARY", 0)), "rb"
            )
        except OSError as exc:
            raise InvalidRequest("unavailable file handoff") from exc
        try:
            actual = os.fstat(handle.fileno())
            if (
                not os.path.samestat(expected, actual)
                or actual.st_nlink != 1
                or actual.st_size > limit
            ):
                raise InvalidRequest("invalid file handoff")
            if consume and os.name != "nt":
                self.path.unlink()
            return handle
        except BaseException:
            handle.close()
            raise

    async def snapshot(self, target: Path, size: int) -> None:
        """Copy to private storage so an open sender handle cannot alter the asset.

        Args:
            target: New staging path owned by the receiver.
            size: Byte count reserved against the plugin's quota.
        """
        with self.open(size) as source:
            await snapshot_file(source, target, size)

    async def claim(self, target: Path, size: int) -> None:
        """Take ownership of the disposable download copy, across devices if needed.

        Args:
            target: Empty Runner-owned temporary file.
            size: Expected byte count.
        """
        await _run_transfer(self._claim, target, size)

    def _claim(self, target: Path, size: int) -> None:
        try:
            with self.open(size) as reader:
                before = os.fstat(reader.fileno())
                if before.st_size != size:
                    raise InvalidRequest("unexpected download size")
            try:
                self.path.replace(target)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                target.unlink()
                with self.open(size) as reader:
                    _write_file(reader, target, size)
                return
            received = target.lstat()
            if (
                not os.path.samestat(before, received)
                or received.st_nlink != 1
                or received.st_size != size
            ):
                raise InvalidRequest("download ticket file changed")
        finally:
            self.discard()


class FileChunks(AsyncIterator[bytes]):
    """Keep a file source available until its consumer selects a transport."""

    def __init__(
        self, source: Path | bytes | BinaryIO, chunk_size: int = 512 * 1024
    ) -> None:
        self._source = source
        self._chunks = self._read(source, chunk_size)

    async def __anext__(self) -> bytes:
        return await anext(self._chunks)

    @staticmethod
    async def _read(source: Path | bytes | BinaryIO, size: int) -> AsyncIterator[bytes]:
        if isinstance(source, bytes):
            for pos in range(0, len(source), size):
                yield source[pos : pos + size]
            return
        if isinstance(source, Path):
            source = await asyncio.to_thread(source.open, "rb")
        with source as file:
            while chunk := await asyncio.to_thread(file.read, size):
                yield chunk

    async def handoff(self, ticket: str | None) -> bool:
        """Offer a bounded Web file, falling back to RPC for larger responses."""
        directory = transfer_directory()
        if ticket is None or directory is None or not isinstance(self._source, Path):
            return False
        file = FileTicket(directory, ticket)
        entry = await asyncio.to_thread(self._source.stat)
        if not stat.S_ISREG(entry.st_mode) or entry.st_size > WEB_FILE_LIMIT:
            return False
        await file.write(self._source, entry.st_size)
        return True
