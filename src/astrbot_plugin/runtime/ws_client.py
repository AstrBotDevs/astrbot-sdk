"""Host client for an already accepted WebSocket connection."""

from __future__ import annotations

from .client import PluginClient


class WSPluginClient(PluginClient):
    """A plugin peer whose process is managed by the external operator."""

    async def wait_exited(self) -> None:
        """Wait for the bound connection to close."""
        if self._transport is not None:
            await self._transport.wait_closed()
