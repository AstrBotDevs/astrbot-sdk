"""Own one local process and its single or multiplexed stdio channel.

Each group slot carries an unchanged SDK stream. One ASCII digit precedes
each JSON line. An empty line for a slot signals EOF from Host to Runner.
Slots belong to this process generation only and are never reassigned.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Self

from ..errors import HostUnavailable, InvalidRequest
from ..protocol import MAX_FRAME_BYTES
from .client import HostCapabilityHandler, PluginClient
from .env import runner_env
from .stdio_logging import forward_stderr
from .transport import FrameTransport, StreamTransport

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


class StdioRunner:
    """Own one local worker. Members share Python state and the event loop."""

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
        self._channels: list[_Channel] = []
        self._available: dict[Path, FrameTransport]
        if len(roots) == 1:
            self._available = {roots[0]: self._link}
        else:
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
        """Start one process, negotiating multiplexing only for multiple roots.

        A single plugin uses the original unprefixed stdio protocol so its
        installed SDK need not provide the group entry point.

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
        if len(roots) == 1:
            args = ["astrbot_plugin.runtime", "--stdio", "--plugin-root", str(roots[0])]
        else:
            args = ["astrbot_plugin.runtime.group", *map(str, roots)]
        try:
            process = await asyncio.create_subprocess_exec(
                str(python_executable),
                "-m",
                *args,
                env=runner_env(env),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_FRAME_BYTES + 2,
            )
        except OSError as exc:
            raise HostUnavailable("could not spawn local Runner") from exc
        worker = cls(roots, process, logger)
        if len(roots) == 1:
            return worker
        try:
            async with asyncio.timeout(15):
                if await worker._link.read() != _READY:
                    raise HostUnavailable("unsupported Runner group transport")
            worker._reader = asyncio.create_task(worker._watch())
            return worker
        except (Exception, asyncio.CancelledError) as exc:
            worker.kill_process()
            await worker.close()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise HostUnavailable(
                "Runner group failed its transport handshake"
            ) from exc

    def claim(self, root: Path) -> FrameTransport:
        """Take the single-use protocol channel assigned to a plugin.

        Args:
            root: One of the plugin directories passed to spawn.

        Returns:
            A channel scoped to the current process generation.

        Raises:
            HostUnavailable: The process has exited.
            ValueError: The directory is unknown or already claimed.
        """
        if not self.is_running:
            raise HostUnavailable("local Runner is unavailable")
        channel = self._available.pop(root.resolve(), None)
        if channel is None:
            raise ValueError("unknown or already claimed Runner member")
        return channel

    def client(
        self,
        root: Path,
        *,
        capability_handler: HostCapabilityHandler | None,
        logger: logging.Logger,
        start_timeout: float,
    ) -> PluginClient:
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
        return PluginClient(
            self.claim(root),
            plugin_root=root,
            on_protocol_error=self.kill_process,
            capability_handler=capability_handler,
            logger=logger,
            start_timeout=start_timeout,
        )

    async def _drain_stderr(self, stderr: asyncio.StreamReader) -> None:
        while True:
            try:
                line = await stderr.readuntil()
            except asyncio.LimitOverrunError as exc:
                # Oversized diagnostics must not stop us draining the pipe.
                line = await stderr.readexactly(exc.consumed)
            except asyncio.IncompleteReadError as exc:
                if exc.partial:
                    forward_stderr(self._logger, exc.partial)
                return
            forward_stderr(self._logger, line)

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
        if self._process.returncode is None:
            if self._reader is not None:
                await asyncio.wait((self._reader,))
            elif not self._closing and not self._link.closed:
                # Before the first handshake there may be no channel reader to
                # signal EOF. After initialization a descendant may keep stderr
                # open. Either the process wait or protocol EOF can finish first.
                exited = asyncio.create_task(self._process.wait())
                eof = asyncio.create_task(self._link.wait_closed())
                try:
                    await asyncio.wait(
                        (exited, eof), return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    exited.cancel()
                    eof.cancel()
                    await asyncio.gather(exited, eof, return_exceptions=True)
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
