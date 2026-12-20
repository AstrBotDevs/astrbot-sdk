from unittest.mock import MagicMock

import pytest

from astrbot_sdk.protocol import AckFrame, CancelFrame, RequestFrame, YieldFrame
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
