import asyncio
from unittest.mock import MagicMock

import pytest

from astrbot_sdk.capabilities import CapabilitySet
from astrbot_sdk.errors import InvalidRequest
from astrbot_sdk.protocol import AckFrame, CancelFrame, RequestFrame, YieldFrame
from astrbot_sdk.runtime.client import PluginClient
from astrbot_sdk.runtime.server import PluginServer


@pytest.mark.asyncio
async def test_closing_inside_a_replay_batch_does_not_acknowledge_unread_events(
    tmp_path, monkeypatch
):
    server = PluginServer(tmp_path, transport=MagicMock())
    sent = []

    async def send(frame):
        sent.append(frame)
        if isinstance(frame, RequestFrame):
            assert frame.params["input"]["batch_deltas"] is True
            queue = server._capability_streams[frame.id]
            queue.put_nowait(YieldFrame(frame.id, 1, "one"))
            queue.put_nowait(YieldFrame(frame.id, 2, ["two", "three"]))

    monkeypatch.setattr(server, "_send", send)
    stream = server._invoke_host_capability_stream("agent.run", "events", {})
    assert await anext(stream) == "one"
    assert await anext(stream) == "two"
    await stream.aclose()
    assert sent[1:] == [AckFrame(sent[0].id, 1), CancelFrame(sent[0].id)]
    assert not server._capability_streams


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capability", "operation", "size", "initial", "window"),
    [
        ("llm.generate", "generate_stream", 1, 1, 1),
        ("agent.run", "events", 1, 16, 128),
        ("agent.run", "events", 16 * 1024, 2, 16),
        ("agent.run", "events", 128 * 1024, 1, 2),
    ],
)
async def test_replay_window_is_bounded_and_acknowledged(
    monkeypatch, capability, operation, size, initial, window
):
    sent = []
    first = asyncio.Event()
    closed = asyncio.Event()

    async def events():
        try:
            for i in range(window + 2):
                yield i
        finally:
            closed.set()

    async def send(frame: YieldFrame):
        sent.append(frame.sequence)
        if len(sent) == 1:
            first.set()
        return size

    async def handle(grant, operation, payload):
        return events()

    client = PluginClient(MagicMock(), capability_handler=handle)
    client._granted_capabilities = CapabilitySet.from_ids(capability)
    request = RequestFrame(
        "run",
        "capability.invoke",
        {"capability": capability, "operation": operation, "pipelined": True},
    )
    monkeypatch.setattr(client, "_send", send)
    task = asyncio.create_task(client._handle_runner_request(request))
    await asyncio.wait_for(first.wait(), 1)
    assert len(sent) == 1
    acks = client._capability_stream_acks["run"]
    for sequence in range(1, window + 3):
        acks.put_nowait(sequence)
        await asyncio.sleep(0)
        limit = initial if sequence == 1 else window
        assert len(sent) == min(window + 2, sequence + limit)
        assert task.done() == (sequence == window + 2)
    await task
    assert sent == list(range(1, window + 3))
    assert closed.is_set() and not client._capability_stream_acks

    closed.clear()
    first.clear()
    sent.clear()
    task = asyncio.create_task(client._handle_runner_request(request))
    await asyncio.wait_for(first.wait(), 1)
    client._capability_stream_acks["run"].put_nowait(2)
    with pytest.raises(InvalidRequest):
        await task
    assert closed.is_set() and not client._capability_stream_acks
