from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from ..errors import InvalidRequest
from ..protocol_registry import JSONValue

if TYPE_CHECKING:
    from pathlib import Path

    from ..context import PluginContext

_STORAGE_CAPABILITY = "storage.kv"


class PluginStorage:
    """Access plugin-scoped persistent storage provided by the Host.

    The Host scopes keys to the plugin across all sessions. Files under
    ``data_dir`` are separate from KV entries.
    """

    def __init__(self, ctx: PluginContext[Any], data_dir: Path) -> None:
        """Initialize the storage service.

        Args:
            ctx: Owning plugin context used for Host invocation.
            data_dir: Runner-local persistent directory for this plugin.
        """
        self._ctx = ctx
        self.data_dir = data_dir

    async def get(self, key: str, default: Any = None) -> Any:
        """Read one value from the plugin KV store.

        Args:
            key: Storage key.
            default: Value returned when the key is missing.

        Returns:
            Stored JSON value or ``default``.
        """
        result = await self._ctx._invoke_capability(
            _STORAGE_CAPABILITY,
            "get",
            {"key": key, "default": default},
        )
        return result.get("value", default)

    async def set(self, key: str, value: JSONValue) -> None:
        """Write one JSON value into the plugin KV store.

        Args:
            key: Storage key.
            value: JSON-compatible value to store.
        """
        await self._ctx._invoke_capability(
            _STORAGE_CAPABILITY,
            "set",
            {"key": key, "value": value},
        )

    async def delete(self, key: str) -> None:
        """Remove one key from the plugin KV store.

        Args:
            key: Storage key.
        """
        await self._ctx._invoke_capability(
            _STORAGE_CAPABILITY,
            "delete",
            {"key": key},
        )

    async def has(self, key: str) -> bool:
        """Check whether a key exists without reading its value.

        Args:
            key: Storage key.

        Returns:
            True even if the stored value is None.
        """
        result = await self._ctx._invoke_capability(
            _STORAGE_CAPABILITY, "has", {"key": key}
        )
        return result["exists"]

    async def clear(self) -> None:
        """Delete this plugin's KV entries across all sessions."""
        await self._ctx._invoke_capability(_STORAGE_CAPABILITY, "clear", {})

    async def keys(self) -> list[str]:
        """Return this plugin's keys in ascending order."""
        result = await self._ctx._invoke_capability(_STORAGE_CAPABILITY, "keys", {})
        return result["keys"]

    async def iter_items(self) -> AsyncIterator[tuple[str, JSONValue]]:
        """Fetch this plugin's entries in ascending key order, one page at a time.

        Yields:
            A key and its stored JSON value.

        Raises:
            InvalidRequest: The Host returns an invalid or non-advancing cursor.
        """
        after = None
        while True:
            page = await self._ctx._invoke_capability(
                _STORAGE_CAPABILITY, "iter_items", {"after": after}
            )
            if not page["items"]:
                if page["has_more"]:
                    raise InvalidRequest("empty storage page cannot advance the cursor")
                return
            cursor = page["items"][-1][0]
            if not isinstance(cursor, str) or (after is not None and cursor <= after):
                raise InvalidRequest("storage cursor did not advance")
            for key, value in page["items"]:
                yield key, value
                del value
            if not page["has_more"]:
                return
            after = cursor
            # Release the previous page and its last value before the next RPC.
            del page

    async def count(self) -> int:
        """Return the number of keys belonging to this plugin."""
        result = await self._ctx._invoke_capability(_STORAGE_CAPABILITY, "count", {})
        return result["count"]
