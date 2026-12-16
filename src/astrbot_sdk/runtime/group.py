"""One private stdio link for a fixed set of mutually trusted plugins.

Each slot carries an unchanged SDK protocol stream. One ASCII digit precedes
each JSON line. An empty line for a slot signals EOF from Host to Runner.
Slots belong to this process generation only and are never reassigned.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Self

from ..errors import HostUnavailable, InvalidRequest
from ..protocol import MAX_FRAME_BYTES
from .env import runner_env
from .stdio_client import HostCapabilityHandler, StdioPluginClient
from .stdio_server import StdioPluginServer
from .transport import FrameTransport, StdioTransport, StreamTransport

_READY = b"astrbot-stdio-group/1\n"
_SLOTS = b"0123456789"


class _Channel:
    """A transport for one peer. The physical transport serializes writes."""

    def __init__(self, link: FrameTransport, index: int) -> None:
        self._link = link
        self._prefix = _SLOTS[index : index + 1]
        self._incoming: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=8)
        self._closed = asyncio.Event()
        self.started = False

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    async def read(self) -> bytes | None:
        return None if self.closed else await self._incoming.get()

    async def write(self, data: bytes) -> None:
        if self.closed:
            raise HostUnavailable("Runner channel closed")
        self.started = True
        await self._link.write(self._prefix + data)

    def finish(self) -> None:
        """Wake the local reader, including on abrupt transport loss."""
        self._closed.set()
        while not self._incoming.empty():
            self._incoming.get_nowait()
        self._incoming.put_nowait(None)

    async def close(self) -> None:
        if not self.closed:
            self.finish()
            if not self._link.closed:
                with contextlib.suppress(HostUnavailable, TimeoutError):
                    async with asyncio.timeout(2):
                        await self._link.write(self._prefix + b"\n")

    async def wait_closed(self) -> None:
        await self._closed.wait()


async def _route(
    read: Callable[[], Awaitable[bytes | None]],
    channels: list[_Channel],
    *,
    host: bool,
) -> None:
    """Fan out complete frames with bounded buffering and broadcast physical EOF."""
    try:
        while line := await read():
            index = line[0] - ord("0")
            if (
                not 0 <= index < len(channels)
                or len(line) > MAX_FRAME_BYTES + 1
                or not line.endswith(b"\n")
                or len(line) < 2
            ):
                raise InvalidRequest("invalid group frame")
            channel = channels[index]
            if host and (not channel.started or len(line) == 2):
                raise InvalidRequest("unsolicited group frame")
            if len(line) == 2:
                channel.finish()
            elif not channel.closed:
                await channel._incoming.put(line[1:])
                if channel.closed:
                    # finish() freed a full queue while put() was waiting.
                    # Discard the late frame rather than retaining it until exit.
                    channel.finish()
    finally:
        for channel in channels:
            channel.finish()


class _GroupClient(StdioPluginClient):
    """One plugin retains its own grants, handshake, peer and cancellation state."""

    def __init__(
        self, root: Path, group: StdioRunnerGroup, channel: _Channel, **kwargs: Any
    ) -> None:
        super().__init__(root, **kwargs)
        self._group = group
        self._channel = channel

    async def _open_transport(self) -> FrameTransport:
        if self._channel.closed or not self._group.is_running:
            raise HostUnavailable("Runner group channel is unavailable")
        return self._channel

    @property
    def is_running(self) -> bool:
        return (
            self._transport is not None
            and not self._channel.closed
            and self._group.is_running
        )

    async def _read_frames(self) -> None:
        await super()._read_frames()
        # A decoder failure stops this reader. Do not let its buffered frames
        # block the shared link indefinitely or keep a corrupt worker alive.
        if not self._channel.closed:
            self._channel.finish()
            self._group.kill_process()

    async def close(self) -> None:
        """Retire the slot even if its initialization or shutdown was cancelled."""
        try:
            if self.handshake is None:
                await self._channel.close()
            await super().close()
        finally:
            await self._channel.close()

    async def wait_exited(self) -> int | None:
        return await self._group.wait_exited()

    def kill_process(self) -> None:
        if self.is_running:
            self._group.kill_process()


class StdioRunnerGroup:
    """Own one local worker. Only group plugins trusted to share a Python process."""

    def __init__(
        self,
        roots: list[Path],
        process: asyncio.subprocess.Process,
        logger: logging.Logger,
    ) -> None:
        assert process.stdin and process.stdout and process.stderr
        self._process = process
        self._logger = logger
        self._link = StreamTransport(process.stdout, process.stdin)
        self._channels = [_Channel(self._link, i) for i in range(len(roots))]
        self._available = dict(zip(roots, self._channels, strict=True))
        self._stderr = asyncio.create_task(self._drain_stderr(process.stderr))
        self._reader: asyncio.Task[None] | None = None
        self._closing = False

    @classmethod
    async def spawn(
        cls,
        roots: list[Path],
        *,
        python_executable: Path | str,
        env: Mapping[str, str],
        logger: logging.Logger,
    ) -> Self:
        """Start a worker and verify transport support before importing any plugin.

        Args:
            roots: Unique directories of the fixed group members.
            python_executable: Python in the prepared shared environment.
            env: Explicit additions to the filtered Runner environment.
            logger: Destination for the child's diagnostic output.

        Returns:
            The ready worker. Each plugin still needs its own initialize call.

        Raises:
            ValueError: The roots do not fit the slot table or are duplicated.
            HostUnavailable: The worker failed to start or lacks this transport.
        """
        roots = [root.resolve() for root in roots]
        if not 1 <= len(roots) <= len(_SLOTS) or len(set(roots)) != len(roots):
            raise ValueError("expected 1 to 10 unique plugin roots")
        try:
            process = await asyncio.create_subprocess_exec(
                str(python_executable),
                "-m",
                "astrbot_sdk.runtime.group",
                *(str(root) for root in roots),
                env=runner_env(env),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_FRAME_BYTES + 2,
            )
        except OSError as exc:
            raise HostUnavailable("could not spawn Runner group") from exc
        group = cls(roots, process, logger)
        try:
            async with asyncio.timeout(15):
                if await group._link.read() != _READY:
                    raise HostUnavailable("unsupported Runner group transport")
            group._reader = asyncio.create_task(group._watch())
            return group
        except (Exception, asyncio.CancelledError) as exc:
            group.kill_process()
            await group.close()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise HostUnavailable(
                "Runner group failed its transport handshake"
            ) from exc

    def client(
        self,
        root: Path,
        *,
        capability_handler: HostCapabilityHandler | None,
        logger: logging.Logger,
        start_timeout: float,
    ) -> StdioPluginClient:
        """Claim one slot for a plugin in this generation.

        Args:
            root: One of the plugin directories passed to spawn.
            capability_handler: Host dispatcher bound to this installation.
            logger: Logger for this plugin's client.
            start_timeout: Initialization timeout in seconds.

        Returns:
            An unstarted, single-use SDK client.

        Raises:
            HostUnavailable: The process has exited.
            ValueError: The directory is unknown or already claimed.
        """
        if not self.is_running:
            raise HostUnavailable("Runner group is unavailable")
        root = root.resolve()
        channel = self._available.pop(root, None)
        if channel is None:
            raise ValueError("unknown or already claimed Runner group member")
        return _GroupClient(
            root,
            self,
            channel,
            capability_handler=capability_handler,
            logger=logger,
            start_timeout=start_timeout,
        )

    async def _drain_stderr(self, stderr: asyncio.StreamReader) -> None:
        # A plugin can write a diagnostic larger than the readline limit.
        while data := await stderr.read(65536):
            self._logger.debug(
                "Runner group stderr: %s", data.decode(errors="replace").rstrip()
            )

    async def _watch(self) -> None:
        try:
            await _route(self._link.read, self._channels, host=True)
        except (OSError, ValueError, InvalidRequest) as exc:
            self._logger.warning("Runner group transport failed: %s", exc)
        finally:
            if not self._closing:
                self.kill_process()

    @property
    def is_running(self) -> bool:
        """Whether the shared process and its transport are available."""
        return (
            not self._closing
            and self._process.returncode is None
            and not self._link.closed
        )

    async def wait_exited(self) -> int | None:
        """Return the physical worker's exit code when it stops."""
        # Process.wait() can wait for inherited stderr handles long after the
        # worker exits. The protocol FD is private. Park until EOF, then let
        # the child watcher publish the exit status. Cancelling a member's
        # wait must not cancel the shared reader.
        if self._reader is not None and self._process.returncode is None:
            await asyncio.wait((self._reader,))
        while self._process.returncode is None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(0.1):
                    return await self._process.wait()
        return self._process.returncode

    def kill_process(self) -> None:
        """Force the entire group to exit, for process-level recovery only."""
        if self._process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._process.kill()

    async def close(self) -> None:
        """Close the physical link after member shutdown and reap the worker."""
        self._closing = True
        try:
            async with asyncio.timeout(5):
                await self._link.close()
                await self.wait_exited()
        except TimeoutError:
            self.kill_process()
            await self.wait_exited()
        finally:
            if self._process.returncode is None:
                self.kill_process()
            # Descendant processes may have inherited a copy of stderr.
            # They must not extend the lifetime of the parent reader tasks.
            tasks = [self._stderr]
            if self._reader is not None:
                tasks.append(self._reader)
            for channel in self._channels:
                channel.finish()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _serve_member(root: Path, channel: _Channel) -> None:
    """Release the router even if a server exits before its slot receives EOF."""
    try:
        await StdioPluginServer(root, transport=channel).serve()
    finally:
        channel.finish()


async def _serve(roots: list[Path]) -> None:
    """Keep the protocol descriptor private before loading any plugin code."""
    with os.fdopen(os.dup(1), "wb") as writer:
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        link = StdioTransport(sys.stdin.buffer, writer)
        channels = [_Channel(link, i) for i in range(len(roots))]
        # POSIX can batch reads without switching to a thread for each frame.
        # Windows anonymous stdin pipes use the standard blocking transport.
        read = link.read
        pipe = None
        if os.name == "posix":
            reader = asyncio.StreamReader(limit=MAX_FRAME_BYTES + 2)
            pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
            )
            read = reader.readline
        try:
            await link.write(_READY)
            async with asyncio.TaskGroup() as tasks:
                for root, channel in zip(roots, channels, strict=True):
                    tasks.create_task(_serve_member(root, channel))
                await _route(read, channels, host=False)
        finally:
            if pipe is not None:
                pipe.close()


if __name__ == "__main__":
    asyncio.run(_serve([Path(arg) for arg in sys.argv[1:]]))
