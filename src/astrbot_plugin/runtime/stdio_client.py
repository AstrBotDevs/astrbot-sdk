"""Convenience client for hosts that run one local plugin directly."""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping
from pathlib import Path

from ..errors import InvalidRequest
from .client import (
    HandlerDescriptor,
    HostCapabilityHandler,
    PluginClient,
    PluginHandshake,
)
from .stdio_runner import StdioRunner
from .transport import FrameTransport

__all__ = [
    "HandlerDescriptor",
    "HostCapabilityHandler",
    "PluginHandshake",
    "StdioPluginClient",
]


class StdioPluginClient(PluginClient):
    """Own a dedicated local worker for the lifetime of one client."""

    def __init__(
        self,
        plugin_root: Path | None,
        *,
        python_executable: Path | str | None = None,
        timeout: float = 10.0,
        logger: logging.Logger | None = None,
        capability_handler: HostCapabilityHandler | None = None,
        env: Mapping[str, str] | None = None,
        start_timeout: float | None = None,
    ) -> None:
        """Configure a standalone local Runner.

        Args:
            plugin_root: Plugin repository root.
            python_executable: Interpreter in the plugin environment.
            timeout: Default RPC and shutdown timeout in seconds.
            logger: Destination for protocol and process diagnostics.
            capability_handler: Dispatcher for authorized Runner-to-Host calls.
            env: Overrides applied to the filtered child environment.
            start_timeout: Initialization deadline in seconds.
        """
        super().__init__(
            self._spawn,
            plugin_root=plugin_root,
            timeout=timeout,
            logger=logger,
            capability_handler=capability_handler,
            start_timeout=start_timeout,
            on_protocol_error=self.kill_process,
        )
        self.python_executable: str = str(python_executable or sys.executable)
        self._extra_env = dict(env or {})
        self._worker: StdioRunner | None = None

    async def _spawn(self) -> FrameTransport:
        if self.plugin_root is None:
            raise InvalidRequest("local runners require a plugin root")
        self._worker = await StdioRunner.spawn(
            [self.plugin_root],
            python_executable=self.python_executable,
            env=self._extra_env,
            logger=self.logger,
        )
        return self._worker.claim(self.plugin_root)

    async def wait_exited(self) -> int | None:
        """Wait for the dedicated process to exit and return its exit code."""
        return await self._worker.wait_exited() if self._worker else None

    def kill_process(self) -> None:
        """Force the dedicated process to exit."""
        if self._worker:
            self._worker.kill_process()

    async def close(self) -> None:
        """Shut down the plugin and reap its dedicated process."""
        if self.handshake is None:
            self.kill_process()
        try:
            await super().close()
        finally:
            if self._worker:
                await self._worker.close()
                self._worker = None
