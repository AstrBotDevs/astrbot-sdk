"""Entry point for local workers hosting multiple SDK plugins."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from ..protocol import MAX_FRAME_BYTES
from .stdio_runner import _READY, _Channel, _route
from .stdio_runner import StdioRunner as StdioRunnerGroup
from .stdio_server import StdioPluginServer
from .transport import StdioTransport

__all__ = ["StdioRunnerGroup"]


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
