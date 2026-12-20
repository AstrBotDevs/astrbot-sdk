import asyncio
from unittest.mock import MagicMock

import pytest

from astrbot_sdk.capabilities import CapabilitySet
from astrbot_sdk.errors import InvalidRequest
from astrbot_sdk.protocol import RequestFrame, YieldFrame
from astrbot_sdk.runtime.client import PluginClient


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capability", "operation", "pipelined", "size", "initial", "window"),
    [
        ("llm.generate", "generate_stream", False, 1, 1, 1),
        ("llm.generate", "generate_stream", True, 1, 8, 8),
        ("llm.generate", "generate_stream", True, 16 * 1024, 2, 2),
        ("llm.observe", "get_contexts", True, 1, 1, 1),
        ("agent.run", "events", True, 1, 16, 128),
        ("agent.run", "events", True, 16 * 1024, 2, 16),
        ("agent.run", "events", True, 128 * 1024, 1, 2),
    ],
)
async def test_stream_window_is_bounded_and_acknowledged(
    monkeypatch, capability, operation, pipelined, size, initial, window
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
    params = {"capability": capability, "operation": operation}
    if pipelined:
        params["pipelined"] = True
    request = RequestFrame("run", "capability.invoke", params)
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
