"""Bootstrap a standalone plugin on the process's private stdio channel."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import BinaryIO

from .server import PluginServer
from .stdio_logging import configure_plugin_logging
from .transport import FrameTransport, StdioTransport


def _open_stdio_writer() -> BinaryIO:
    """Reserve stdout for protocol frames before loading any plugin code."""
    writer = os.fdopen(os.dup(1), "wb", closefd=True)
    # Redirect both Python prints and stdout inherited by plugin subprocesses.
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    configure_plugin_logging()
    return writer


class StdioPluginServer(PluginServer):
    """Serve one SDK plugin over newline-delimited stdio frames."""

    def __init__(
        self,
        plugin_root: Path,
        *,
        reader: BinaryIO | None = None,
        writer: BinaryIO | None = None,
        transport: FrameTransport | None = None,
    ) -> None:
        """Initialize the Runner server.

        Args:
            plugin_root: Plugin repository root.
            reader: Binary input stream. Defaults to process stdin.
            writer: Binary output stream. Defaults to process stdout.
            transport: Frame transport override (e.g. WebSocket). Defaults to
                a stdio transport over reader/writer.
        """
        if transport is None and writer is None:
            writer = _open_stdio_writer()
        # A shared worker has one environment but a distinct path per installation.
        paths = os.environ.get("ASTRBOT_SDK_DATA_DIRS")
        super().__init__(
            plugin_root,
            data_dir=Path(json.loads(paths)[str(plugin_root.resolve())])
            if paths
            else None,
            transport=transport
            or StdioTransport(reader or sys.stdin.buffer, writer or sys.stdout.buffer),
        )


async def serve_stdio_plugin(plugin_root: Path) -> None:
    """Run one plugin Runner on process stdio.

    Args:
        plugin_root: Plugin repository root.
    """
    await StdioPluginServer(plugin_root).serve()
