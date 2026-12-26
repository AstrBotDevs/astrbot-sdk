from __future__ import annotations

import asyncio
import base64
import math
import re
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ..assets import AssetRef
from ..errors import InvalidRequest
from ..file_transfer import FileChunks, FileTicket, transfer_directory
from ..message_components import (
    MediaSegment,
    Node,
    Nodes,
)
from ..messages import MessageChain

if TYPE_CHECKING:
    from ..context import PluginContext

_ASSETS_CAPABILITY = "assets.transfer"
# Chunks stay small so every protocol frame remains bounded and other RPC
# traffic on the same connection is not starved.
_CHUNK_BYTES = 256 * 1024
# Small uploads cost less inline than an extra RPC and two filesystem copies.
_LOCAL_FILE_THRESHOLD = 128 * 1024

AssetLifetime = Literal["persistent", "event", "temporary"] | timedelta


class AssetService:
    """Transfer media blobs between the Runner and the Host asset store."""

    def __init__(self, ctx: PluginContext) -> None:
        """Initialize the service.

        Args:
            ctx: Owning plugin context used for Host invocation.
        """
        self._ctx = ctx

    def _lifetime_scope(self, lifetime: AssetLifetime) -> dict[str, str | float]:
        """Encode the requested lifetime for a new Host asset."""
        if lifetime == "persistent":
            return {}
        if lifetime == "event":
            event = self._ctx._ambient_event()
            if event is None or not event._source_token:
                raise InvalidRequest("event lifetime requires an active Host event")
            return {"source_token": event._source_token}
        if lifetime == "temporary":
            return {"ttl_seconds": 3600.0}
        if isinstance(lifetime, timedelta):
            seconds = lifetime.total_seconds()
            if not math.isfinite(seconds) or seconds <= 0:
                raise InvalidRequest("asset lifetime must be positive and finite")
            return {"ttl_seconds": seconds}
        raise InvalidRequest("unknown asset lifetime")

    async def upload(
        self,
        source: Path | bytes,
        *,
        filename: str | None = None,
        media_type: str | None = None,
        lifetime: AssetLifetime = "persistent",
    ) -> AssetRef:
        """Upload a local blob into the Host asset store.

        A local Host can offer a staging file. Other transfers use inline
        data or bounded RPC chunks.

        Args:
            source: Local file or in-memory bytes.
            filename: Optional display filename.
            media_type: Optional MIME type.
            lifetime: Keep until released, for the current event, for one hour
                ("temporary"), or for a positive duration.

        Returns:
            Reference to the stored asset.

        Raises:
            InvalidRequest: The lifetime is invalid or the event is unavailable.
        """
        scope = self._lifetime_scope(lifetime)
        directory = transfer_directory()
        if isinstance(source, Path):
            size = (await asyncio.to_thread(source.stat)).st_size
            filename = filename or source.name
        else:
            source = bytes(source)
            size = len(source)

        metadata: dict[str, object] = {
            "filename": filename,
            "media_type": media_type,
            "size": size,
            **scope,
        }
        if size < _LOCAL_FILE_THRESHOLD or (directory is None and size <= _CHUNK_BYTES):
            data = (
                await asyncio.to_thread(source.read_bytes)
                if isinstance(source, Path)
                else source
            )
            result = await self._ctx._invoke_capability(
                _ASSETS_CAPABILITY,
                "upload_scoped" if scope else "upload",
                {**metadata, "data": base64.b64encode(data).decode("ascii")},
            )
            return result["asset"]

        if directory is not None:
            metadata["local_file"] = True
        begin = await self._ctx._invoke_capability(
            _ASSETS_CAPABILITY,
            "upload_begin_scoped" if scope else "upload_begin",
            metadata,
        )
        upload_id = str(begin["upload_id"])
        try:
            ticket = begin.get("file_ticket")
            if directory is not None and ticket is not None:
                await FileTicket(directory, ticket).write(source, size)
            else:
                seq = 0
                async for chunk in FileChunks(source, _CHUNK_BYTES):
                    await self._ctx._invoke_capability(
                        _ASSETS_CAPABILITY,
                        "upload_chunk",
                        {
                            "upload_id": upload_id,
                            "seq": seq,
                            "data": base64.b64encode(chunk).decode("ascii"),
                        },
                    )
                    seq += 1
            commit = await self._ctx._invoke_capability(
                _ASSETS_CAPABILITY,
                "upload_commit",
                {"upload_id": upload_id},
            )
            return commit["asset"]
        except BaseException:
            with suppress(Exception, asyncio.CancelledError):
                await self._ctx._invoke_capability(
                    _ASSETS_CAPABILITY, "upload_abort", {"upload_id": upload_id}
                )
            raise

    async def retain(
        self,
        asset: AssetRef,
        *,
        lifetime: AssetLifetime = "persistent",
    ) -> AssetRef:
        """Keep a plugin-owned copy on the Host without downloading it.

        Args:
            asset: Media from the active event or an asset owned by this plugin.
            lifetime: Same as upload(), persistent by default.

        Returns:
            A new reference with an independent lifetime. The source is unchanged.

        Raises:
            InvalidRequest: The lifetime is invalid or the event is unavailable.
            CapabilityDenied: The source is expired or inaccessible.
        """
        result = await self._ctx._invoke_capability(
            _ASSETS_CAPABILITY,
            "retain",
            {"asset_id": asset.id, **self._lifetime_scope(lifetime)},
        )
        return result["asset"]

    async def release(self, asset: AssetRef) -> None:
        """Release an asset, allowing a pending event reply to finish first.

        Args:
            asset: Reference no longer needed by the plugin.
        """
        payload = {"asset_id": asset.id}
        event = self._ctx._ambient_event()
        if event is not None and event._source_token:
            payload["source_token"] = event._source_token
        await self._ctx._invoke_capability(_ASSETS_CAPABILITY, "release", payload)

    @asynccontextmanager
    async def temporary(
        self,
        source: Path | bytes,
        *,
        filename: str | None = None,
        media_type: str | None = None,
    ) -> AsyncIterator[AssetRef]:
        """Upload for one hour at most and release when the block exits.

        Args:
            source: Local file or in-memory bytes.
            filename: Optional display filename.
            media_type: Optional MIME type.

        Yields:
            A temporary reference for use inside the block.
        """
        asset = await self.upload(
            source, filename=filename, media_type=media_type, lifetime="temporary"
        )
        try:
            yield asset
        except BaseException:
            # A disconnected Host must not hide the original error or cancellation.
            with suppress(Exception, asyncio.CancelledError):
                await self.release(asset)
            raise
        else:
            await self.release(asset)

    async def download(self, asset: AssetRef) -> Path:
        """Download an asset into a Runner-local file.

        Args:
            asset: Asset reference to fetch.

        Returns:
            Path of the downloaded local file. The caller owns its cleanup.

        Raises:
            InvalidRequest: The Host returned malformed or incomplete data.
        """
        directory = transfer_directory()
        params: dict[str, object] = {"asset_id": asset.id}
        if directory is not None:
            params["local_file"] = True
        stat = await self._ctx._invoke_capability(_ASSETS_CAPABILITY, "stat", params)
        size = int(stat.get("size", 0))
        filename = stat.get("filename") or asset.filename or "asset"
        # Host-provided metadata must never escape the Runner's temp directory.
        suffix = re.sub(r"[^\w.-]", "_", str(filename))[-64:]
        offset = 0
        handle = tempfile.NamedTemporaryFile(
            mode="wb",
            prefix="asset_",
            suffix=f"_{suffix}",
            delete=False,
        )
        target = Path(handle.name)
        try:
            ticket = stat.get("file_ticket")
            if directory is not None and ticket is not None:
                handle.close()
                await FileTicket(directory, ticket).claim(target, size)
                return target
            with handle:
                while offset < size:
                    length = min(_CHUNK_BYTES, size - offset)
                    result = await self._ctx._invoke_capability(
                        _ASSETS_CAPABILITY,
                        "read",
                        {"asset_id": asset.id, "offset": offset, "length": length},
                    )
                    try:
                        chunk = base64.b64decode(result["data"], validate=True)
                    except (TypeError, ValueError) as exc:
                        raise InvalidRequest("invalid base64 asset chunk") from exc
                    if len(chunk) != length:
                        raise InvalidRequest("unexpected asset chunk length")
                    handle.write(chunk)
                    offset += length
        except BaseException:
            with suppress(OSError, asyncio.CancelledError):
                await asyncio.to_thread(target.unlink, missing_ok=True)
            raise
        return target


async def prepare_outbound_chain(
    chain: MessageChain,
    assets: AssetService,
    *,
    lifetime: Literal["persistent", "event"] = "persistent",
) -> MessageChain:
    """Replace local media sources with uploaded asset references.

    Args:
        chain: Outbound chain possibly containing Path or bytes sources.
        assets: Asset service used for uploading.
        lifetime: Scope of automatically uploaded media, including nested nodes.

    Returns:
        Chain in which every media source is an AssetRef or public URL.
    """
    segments = []
    for segment in chain:
        if isinstance(segment, MediaSegment) and isinstance(
            segment.source,
            Path | bytes,
        ):
            explicit = getattr(segment, "filename", None)
            if isinstance(segment.source, Path):
                upload_filename = explicit or segment.source.name
            else:
                upload_filename = explicit
            asset = await assets.upload(
                segment.source,
                filename=upload_filename,
                media_type=segment.media_type,
                lifetime=lifetime,
            )
            extra = {"filename": explicit} if explicit is not None else {}
            segments.append(
                type(segment)(
                    source=asset,
                    media_type=segment.media_type,
                    **extra,
                ),
            )
        elif isinstance(segment, Node):
            prepared = await prepare_outbound_chain(
                MessageChain(*segment.content),
                assets,
                lifetime=lifetime,
            )
            segments.append(
                Node(
                    sender_id=segment.sender_id,
                    content=prepared,
                    sender_name=segment.sender_name,
                ),
            )
        elif isinstance(segment, Nodes):
            prepared_nodes = []
            for node in segment.nodes:
                prepared = await prepare_outbound_chain(
                    MessageChain(*node.content),
                    assets,
                    lifetime=lifetime,
                )
                prepared_nodes.append(
                    Node(
                        sender_id=node.sender_id,
                        content=prepared,
                        sender_name=node.sender_name,
                    ),
                )
            segments.append(Nodes(nodes=prepared_nodes))
        else:
            segments.append(segment)
    return MessageChain(*segments)
