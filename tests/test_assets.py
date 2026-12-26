from __future__ import annotations

import asyncio
import base64
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml

from astrbot_plugin.agents import ImageInput
from astrbot_plugin.assets import AssetRef
from astrbot_plugin.capabilities import CapabilityGrant, CapabilitySet
from astrbot_plugin.context import PluginContext, PluginInfo, PluginRuntimeKind
from astrbot_plugin.errors import InvalidRequest
from astrbot_plugin.events import (
    UMO,
    IncomingMessage,
    MessageEvent,
    MessageType,
    PlatformInfo,
    Sender,
)
from astrbot_plugin.message_components import (
    Face,
    Forward,
    Image,
    Node,
    Plain,
    UnknownSegment,
)
from astrbot_plugin.messages import MessageChain
from astrbot_plugin.messages import MessageChain as _MC  # noqa: F401
from astrbot_plugin.protocol.codec import decode_message_chain, encode_message_chain
from astrbot_plugin.runtime import StdioPluginClient
from astrbot_plugin.services import prepare_outbound_chain


def make_event() -> MessageEvent:
    return MessageEvent(
        umo=UMO("platform-1", MessageType.PRIVATE, "user-1"),
        platform=PlatformInfo("platform-1", "webchat"),
        message=IncomingMessage(
            id="message-1",
            chain=MessageChain(Plain("/pic")),
            sender=Sender("user-1", "Moon"),
            timestamp=datetime.now(UTC),
            type=MessageType.PRIVATE,
        ),
    )


def write_plugin(plugin_root: Path, source: str) -> None:
    plugin_root.mkdir()
    (plugin_root / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 2,
                "name": f"plugin_{plugin_root.name}",
                "desc": "assets test plugin",
                "author": "AstrBot",
                "version": "1.0.0",
                "runtime": {
                    "api": "sdk",
                    "entrypoint": "main:TestPlugin",
                },
            }
        ),
        encoding="utf-8",
    )
    (plugin_root / "main.py").write_text(source, encoding="utf-8")


def make_assets(grants=("assets.transfer",), invoker=None):
    import logging

    ctx = PluginContext(
        plugin=PluginInfo(
            id="test/plugin",
            name="plugin",
            version="1.0.0",
            runtime_kind=PluginRuntimeKind.SDK,
        ),
        config={},
        logger=logging.getLogger("test"),
        capabilities=CapabilitySet.from_ids(*grants),
        _host_capability_invoker=invoker,
    )
    return ctx.assets


def test_face_and_forward_roundtrip() -> None:
    chain = MessageChain(Plain("hi"), Face(id=14), Forward(id="fwd-1"))
    decoded = decode_message_chain(encode_message_chain(chain))
    assert decoded[1] == Face(id=14)
    assert decoded[2] == Forward(id="fwd-1")


def test_unregistered_segment_type_downgrades_on_decode() -> None:
    decoded = decode_message_chain(
        [{"type": "Dice", "value": "6", "title": "roll"}],
    )
    assert isinstance(decoded[0], UnknownSegment)
    assert decoded[0].segment_type == "Dice"
    assert decoded[0].data["title"] == "roll"


@pytest.mark.asyncio
async def test_upload_inline_for_small_payload() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def invoker(capability: str, operation: str, payload: dict[str, Any]):
        calls.append((operation, payload))
        if operation == "upload":
            return {"asset": AssetRef(id="ast_1", size=len(payload["data"]))}
        raise AssertionError(operation)

    assets = make_assets(invoker=invoker)
    ref = await assets.upload(b"hello", filename="a.txt")
    assert ref.id == "ast_1"
    assert [op for op, _ in calls] == ["upload"]
    assert base64.b64decode(calls[0][1]["data"]) == b"hello"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lifetime", "begin"),
    [("persistent", "upload_begin"), (timedelta(seconds=1.5), "upload_begin_scoped")],
)
async def test_upload_chunked_for_large_payload(
    lifetime, begin, tmp_path, monkeypatch
) -> None:
    # A Host can decline local handoff without interrupting a chunked upload.
    if lifetime == "persistent":
        monkeypatch.setenv("ASTRBOT_SDK_TRANSFER_DIR", str(tmp_path))
    ops: list[str] = []
    received = bytearray()

    async def invoker(capability: str, operation: str, payload: dict[str, Any]):
        ops.append(operation)
        if operation == begin:
            if lifetime == "persistent":
                assert payload["local_file"]
            if lifetime != "persistent":
                assert payload["ttl_seconds"] == 1.5
            return {"upload_id": "up_1"}
        if operation == "upload_chunk":
            received.extend(base64.b64decode(payload["data"]))
            return {}
        if operation == "upload_commit":
            return {"asset": AssetRef(id="ast_9")}
        raise AssertionError(operation)

    assets = make_assets(invoker=invoker)
    data = bytes(range(256)) * 3000  # ~750 KiB, forces three chunks
    ref = await assets.upload(data, lifetime=lifetime)
    assert ref.id == "ast_9"
    assert ops == [
        begin,
        "upload_chunk",
        "upload_chunk",
        "upload_chunk",
        "upload_commit",
    ]
    assert bytes(received) == data


@pytest.mark.asyncio
async def test_local_file_tickets_preserve_source_and_transfer_download_ownership(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ASTRBOT_SDK_TRANSFER_DIR", str(tmp_path))
    source = tmp_path / "source.png"
    data = b"png" * 65536
    source.write_bytes(data)
    upload = tmp_path / ("a" * 32 + ".part")
    download = tmp_path / ("b" * 32 + ".part")
    ref = AssetRef("ast_1", filename=source.name)

    async def host(_grant, operation, payload):
        if operation == "upload_begin_scoped":
            assert payload["local_file"] and payload["ttl_seconds"] == 3600
            return {"upload_id": "up_1", "file_ticket": upload.name}
        if operation == "upload_commit":
            assert upload.read_bytes() == data
            return {"asset": ref}
        if operation == "stat":
            assert payload["local_file"]
            download.write_bytes(upload.read_bytes())
            return {"size": len(data), "file_ticket": download.name}
        raise AssertionError(operation)

    assets = make_assets(invoker=host)
    result = await assets.upload(source, lifetime="temporary")
    path = await assets.download(result)
    try:
        assert not download.exists()
        assert path.suffix == ".png" and path.read_bytes() == data
        path.write_bytes(b"updated")
        assert upload.read_bytes() == source.read_bytes() == data
    finally:
        path.unlink()


@pytest.mark.asyncio
async def test_runner_rejects_unsafe_or_mismatched_file_tickets(tmp_path, monkeypatch):
    directory = tmp_path / "handoff"
    directory.mkdir()
    monkeypatch.setenv("ASTRBOT_SDK_TRANSFER_DIR", str(directory))
    source = tmp_path / "payload"
    source.write_bytes(b"payload" * 32768)
    outside = tmp_path / ("a" * 32 + ".part")
    outside.touch()
    host = AsyncMock(
        side_effect=[
            {"upload_id": "up_1", "file_ticket": f"../{outside.name}"},
            {},
            {"size": 10, "file_ticket": outside.name},
        ]
    )
    assets = make_assets(invoker=host)
    with pytest.raises(InvalidRequest):
        await assets.upload(source)
    host.assert_awaited_with("assets.transfer", "upload_abort", {"upload_id": "up_1"})
    assert outside.read_bytes() == b""
    (directory / outside.name).write_bytes(b"short")
    with pytest.raises(InvalidRequest):
        await assets.download(AssetRef("ast_1"))
    assert not list(directory.iterdir())


@pytest.mark.asyncio
async def test_event_asset_uses_current_host_token() -> None:
    host = AsyncMock(return_value={"asset": AssetRef("ast_1")})
    assets = make_assets(invoker=host)
    for lifetime in ("event", timedelta(0), timedelta(seconds=-1)):
        with pytest.raises(InvalidRequest):
            await assets.upload(b"data", lifetime=lifetime)
        with pytest.raises(InvalidRequest):
            await assets.retain(AssetRef("ast_1"), lifetime=lifetime)
    host.assert_not_awaited()
    token = assets._ctx._bind_ambient_event(replace(make_event(), _source_token="t"))
    try:
        ref = await assets.upload(b"data", lifetime="event")
        assert host.await_args.args[1] == "upload_scoped"
        assert host.await_args.args[2]["source_token"] == "t"
        assert "media_source_token" not in host.await_args.args[2]
        await assets.release(ref)
        host.assert_awaited_with(
            "assets.transfer",
            "release",
            {"asset_id": ref.id, "source_token": "t", "media_source_token": "t"},
        )
    finally:
        assets._ctx._reset_ambient_event(token)


@pytest.mark.asyncio
async def test_retain_keeps_bytes_on_host_and_scopes_the_new_reference() -> None:
    source = AssetRef("evt_1", filename="cat.png", size=123)
    retained = AssetRef("ast_1", filename="cat.png", size=123)
    host = AsyncMock(return_value={"asset": retained})
    assets = make_assets(invoker=host)
    token = assets._ctx._bind_ambient_event(replace(make_event(), _source_token="t"))
    try:
        assert await assets.retain(source) == retained
        payload = {"asset_id": source.id, "media_source_token": "t"}
        host.assert_awaited_once_with("assets.transfer", "retain", payload)
        await assets.retain(source, lifetime="event")
        host.assert_awaited_with(
            "assets.transfer", "retain", {**payload, "source_token": "t"}
        )
    finally:
        assets._ctx._reset_ambient_event(token)
    await assets.retain(retained, lifetime="temporary")
    host.assert_awaited_with(
        "assets.transfer", "retain", {"asset_id": retained.id, "ttl_seconds": 3600.0}
    )
    await assets.retain(retained, lifetime=timedelta(seconds=1.5))
    host.assert_awaited_with(
        "assets.transfer", "retain", {"asset_id": retained.id, "ttl_seconds": 1.5}
    )


@pytest.mark.asyncio
async def test_media_scope_is_independent_of_agent_target_and_limited_to_caller() -> (
    None
):
    host = AsyncMock(return_value="run_id")
    ctx = make_assets(("agent.run", "llm.generate", "message.wait"), host)._ctx
    other = make_assets(("agent.run",), host)._ctx
    ref = AssetRef("ast_1")
    target = replace(make_event(), _source_token="target")

    async def stream(capability, operation, payload):
        yield payload["media_source_token"]

    ctx._host_capability_stream_invoker = stream
    binding = ctx._bind_ambient_event(replace(make_event(), _source_token="caller"))
    try:
        await ctx.agent.run_turn(input_message=[ImageInput(ref)], source_event=target)
        payload = host.await_args.args[2]
        assert payload["source_event_id"] == "target"
        assert payload["media_source_token"] == "caller"
        assert [token async for token in ctx.llm.stream("describe")] == ["caller"]
        async with ctx.sessions.wait():
            assert host.await_args.args[2]["media_source_token"] == "caller"
        assert "media_source_token" not in host.await_args.args[2]
        await other.agent.run_turn(input_message=[], conversation_id="background")
        assert "media_source_token" not in host.await_args.args[2]
    finally:
        ctx._reset_ambient_event(binding)
    await ctx.agent.run_turn(input_message=[], conversation_id="background")
    assert "media_source_token" not in host.await_args.args[2]


@pytest.mark.asyncio
async def test_temporary_releases_without_masking_cancellation() -> None:
    ref = AssetRef("ast_1")
    host = AsyncMock(side_effect=[{"asset": ref}, RuntimeError("release failed")])
    with pytest.raises(asyncio.CancelledError):
        async with make_assets(invoker=host).temporary(b"data"):
            assert host.await_args.args[2]["ttl_seconds"] == 3600
            raise asyncio.CancelledError
    host.assert_awaited_with("assets.transfer", "release", {"asset_id": ref.id})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "failure"),
    [("upload_chunk", RuntimeError), ("upload_commit", asyncio.CancelledError)],
)
async def test_upload_aborts_on_failure(stage, failure) -> None:
    ops: list[str] = []

    async def invoker(capability: str, operation: str, payload: dict[str, Any]):
        ops.append(operation)
        if operation == "upload_begin":
            return {"upload_id": "up_1"}
        if operation == stage:
            raise failure("boom")
        if operation == "upload_abort":
            raise RuntimeError("abort failed")
        return {}

    assets = make_assets(invoker=invoker)
    with pytest.raises(failure, match="boom"):
        await assets.upload(b"x" * (300 * 1024))
    assert ops[-2:] == [stage, "upload_abort"]


@pytest.mark.asyncio
async def test_download_downloads_in_chunks(tmp_path: Path) -> None:
    payload = b"z" * (600 * 1024)

    async def invoker(capability: str, operation: str, params: dict[str, Any]):
        assert params["media_source_token"] == "current"
        if operation == "stat":
            return {"size": len(payload), "filename": "big.bin"}
        if operation == "read":
            chunk = payload[params["offset"] : params["offset"] + params["length"]]
            return {"data": base64.b64encode(chunk).decode("ascii")}
        raise AssertionError(operation)

    assets = make_assets(invoker=invoker)
    binding = assets._ctx._bind_ambient_event(
        replace(make_event(), _source_token="current")
    )
    try:
        path = await assets.download(AssetRef(id="ast_1"))
    finally:
        assets._ctx._reset_ambient_event(binding)
    assert path.read_bytes() == payload
    path.unlink()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_result", "error"),
    [
        (RuntimeError("read failed"), RuntimeError),
        ({"data": "YQ=="}, InvalidRequest),  # One byte instead of two.
        ({"data": "YWI=!"}, InvalidRequest),  # Trailing garbage after valid data.
    ],
)
async def test_failed_download_removes_partial_file(
    tmp_path, monkeypatch, read_result, error
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    host = AsyncMock(side_effect=[{"size": 2}, read_result])
    with pytest.raises(error):
        await make_assets(invoker=host).download(AssetRef("ast_1"))
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_prepare_outbound_replaces_local_sources(tmp_path: Path) -> None:
    async def invoker(capability: str, operation: str, payload: dict[str, Any]):
        if operation == "upload":
            return {"asset": AssetRef(id="ast_1")}
        raise AssertionError(operation)

    local = tmp_path / "note.txt"
    local.write_text("hi", encoding="utf-8")
    chain = MessageChain(
        Plain("look"),
        Image.from_file(local),
        Image.from_url("https://example.com/a.png"),
        Node(sender_id="1", content=[Image.from_bytes(b"raw")]),
    )
    prepared = await prepare_outbound_chain(chain, make_assets(invoker=invoker))
    assert isinstance(prepared[1].source, AssetRef)
    assert prepared[2].source == "https://example.com/a.png"
    assert isinstance(prepared[3].content[0].source, AssetRef)
    # Local sources no longer reach the protocol encoder.
    encode_message_chain(prepared)


@pytest.mark.asyncio
async def test_runner_auto_uploads_bytes_before_yield(tmp_path: Path) -> None:
    plugin_root = tmp_path / "assets_e2e"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import MessageEvent, Star, on
from astrbot_plugin.message_components import Image

class TestPlugin(Star):
    @on.command("pic")
    async def pic(self, event: MessageEvent):
        yield event.chain_result(Image.from_bytes(b"fake-png", media_type="image/png"))
""",
    )
    uploads: list[dict[str, Any]] = []

    async def host_handler(grant: CapabilityGrant, operation: str, payload: Any):
        if grant.id == "assets.transfer" and operation == "upload":
            uploads.append(payload)
            return {"asset": AssetRef(id="ast_host_1", size=8)}
        raise AssertionError(f"{grant.id} {operation}")

    client = StdioPluginClient(
        plugin_root,
        python_executable=Path(sys.executable),
        capability_handler=host_handler,
    )
    try:
        await client.start()
        results = [r async for r in client.invoke("pic", make_event())]
        message = results[0].message
        assert isinstance(message[0].source, AssetRef)
        assert message[0].source.id == "ast_host_1"
        assert base64.b64decode(uploads[0]["data"]) == b"fake-png"
    finally:
        await client.close()
