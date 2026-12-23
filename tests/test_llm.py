from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from astrbot_plugin import hooks
from astrbot_plugin.capabilities import CapabilityGrant, CapabilitySet
from astrbot_plugin.conversations import Message
from astrbot_plugin.errors import (
    InvalidPluginDefinition,
    InvalidRequest,
    RemotePluginError,
)
from astrbot_plugin.llm import ChatChunk, ChatResponse, ProviderInfo, ProviderKind
from astrbot_plugin.runtime import StdioPluginClient
from tests.test_conversations import make_context, make_event, write_plugin


@pytest.mark.asyncio
async def test_llm_service_routes_operations() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    info = ProviderInfo(
        id="p1",
        kind=ProviderKind.CHAT,
        model="gpt-x",
        provider_type="openai",
    )

    async def invoker(capability: str, operation: str, payload: dict[str, Any]):
        calls.append((operation, payload))
        if operation == "current_provider":
            return {"provider": info}
        if operation == "list_providers":
            return {"providers": [info]}
        if operation == "generate":
            return {"response": ChatResponse(content="hi there")}
        raise AssertionError(operation)

    ctx = make_context(
        grants=CapabilitySet.from_ids("llm.generate"),
        invoker=invoker,
    )
    assert await ctx.llm.current_provider(ProviderKind.CHAT) == info
    assert await ctx.llm.list_providers(ProviderKind.CHAT) == [info]
    history = Message(role="assistant", content="previous reply")
    response = await ctx.llm.generate(
        "hello",
        messages=(history,),
        chat_provider_id="p1",
        system_prompt="be brief",
        tools=("weather",),
    )
    assert response.content == "hi there"
    assert [op for op, _ in calls] == ["current_provider", "list_providers", "generate"]
    assert calls[2][1]["messages"] == [history, Message(role="user", content="hello")]
    assert calls[2][1]["provider_id"] == "p1"
    assert calls[2][1]["system_prompt"] == "be brief"
    assert calls[2][1]["tools"] == ("weather",)


def test_unknown_batching_fails_before_registration_or_rpc() -> None:
    with pytest.raises(InvalidPluginDefinition, match="batching"):
        hooks.llm_chunk(batching="unknown")
    with pytest.raises(InvalidRequest, match="batching"):
        make_context().llm.stream("hello", batching="unknown")


@pytest.mark.asyncio
async def test_stdio_end_to_end_llm_generate_and_stream(tmp_path: Path) -> None:
    plugin_root = tmp_path / "llm_e2e"
    write_plugin(
        plugin_root,
        """
from contextlib import aclosing
from astrbot_plugin import MessageEvent, Star, on

class TestPlugin(Star):
    @on.command("ask")
    async def ask(self, event: MessageEvent, question: str):
        response = await self.context.llm.generate(question)
        yield event.plain_result(f"once:{response.content}")

    @on.command("flow")
    async def flow(self, event: MessageEvent, question: str):
        chunks = []
        options = {"batching": "heavy"} if question == "full" else {}
        async with aclosing(self.context.llm.stream(question, **options)) as stream:
            async for chunk in stream:
                chunks.append(chunk.delta)
                if question == "early" or (question == "two" and len(chunks) == 2):
                    break
        yield event.plain_result(f"streamed:{''.join(chunks)}")
""",
        required_capabilities=("llm.generate",),
    )

    waiting = asyncio.Event()
    closed: asyncio.Queue[str] = asyncio.Queue()
    read_ahead = []

    async def host_handler(grant: CapabilityGrant, operation: str, payload: Any):
        if operation == "generate":
            return {"response": ChatResponse(content="one-shot")}
        if operation == "generate_stream":
            question = payload["messages"][0].content
            assert payload["batching"] == (
                "heavy" if question == "full" else "moderate"
            )

            async def gen():
                try:
                    yield ChatChunk(delta="hel")
                    if question == "cancel":
                        waiting.set()
                        await asyncio.Event().wait()
                    yield ChatChunk(delta="lo!")
                    if question == "two":
                        for i in range(20):
                            read_ahead.append(i)
                            yield ChatChunk(delta=str(i))
                finally:
                    closed.put_nowait(question)

            return gen()
        raise AssertionError(operation)

    client = StdioPluginClient(
        plugin_root,
        python_executable=Path(sys.executable),
        capability_handler=host_handler,
    )
    try:
        await client.start(
            granted_capabilities=CapabilitySet.from_ids("llm.generate"),
        )
        results = [r async for r in client.invoke("ask", make_event(), question="q1")]
        assert [r.message.text for r in results if r] == ["once:one-shot"]

        for question, expected in (
            ("full", "hello!"),
            ("early", "hel"),
            ("two", "hello!"),
        ):
            stream = client.invoke("flow", make_event(), question=question)
            assert [r.message.text async for r in stream if r] == [
                f"streamed:{expected}"
            ]
            assert await asyncio.wait_for(closed.get(), 2) == question
        assert 1 <= len(read_ahead) <= 7

        stream = client.invoke("flow", make_event(), question="cancel")
        call = asyncio.create_task(anext(stream))
        await asyncio.wait_for(waiting.wait(), 2)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert await asyncio.wait_for(closed.get(), 2) == "cancel"
        assert await client.ping()
        assert not client._capability_stream_acks
        assert not client._peer._inbound
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_llm_chunk_observer_is_read_only_and_closes_failed_stream(tmp_path: Path):
    root = tmp_path / "chunk_observer"
    write_plugin(
        root,
        """
from astrbot_plugin import Star, hooks

class TestPlugin(Star):
    @hooks.llm_chunk(batching="light")
    async def watch(self, event, chunk):
        event.set_extra("local", True)
        self.seen = getattr(self, "seen", "") + (chunk.reasoning_delta or chunk.delta)

    @hooks.llm_chunk()
    async def invalid(self, chunk):
        assert self.seen == "thinkanswer"
        return chunk
""",
        required_capabilities=("llm.observe",),
    )
    closed = asyncio.Event()

    async def chunks():
        try:
            yield ChatChunk("", "think")
            yield ChatChunk("answer")
        finally:
            closed.set()

    async def host(grant, operation, payload):
        assert (grant.id, operation) == ("llm.observe", "stream_chunks")
        assert payload == {"stream_id": "s"}
        return chunks()

    client = StdioPluginClient(root, capability_handler=host)
    try:
        handshake = await client.start(
            granted_capabilities=CapabilitySet.from_ids("llm.observe")
        )
        assert {h.id: h.details for h in handshake.handlers} == {
            "watch": {"stage": "llm_chunk", "batching": "light"},
            "invalid": {"stage": "llm_chunk", "batching": "moderate"},
        }
        event = make_event()
        result = await client.invoke_hook(
            "watch", event, "llm_chunk", {"stream_id": "s"}
        )
        assert result["writes"] == [] and not event._extra_writes
        closed.clear()
        with pytest.raises(RemotePluginError, match="must return None"):
            await client.invoke_hook("invalid", event, "llm_chunk", {"stream_id": "s"})
        await asyncio.wait_for(closed.wait(), timeout=2)
        assert await client.ping() and not client._capability_stream_acks
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_ambient_umo_defaults_to_event_session(tmp_path: Path) -> None:
    plugin_root = tmp_path / "llm_ambient"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import MessageEvent, Star, on

class TestPlugin(Star):
    @on.command("whoami")
    async def whoami(self, event: MessageEvent):
        response = await self.context.llm.generate("ping")
        yield event.plain_result(response.content)
""",
        required_capabilities=("llm.generate",),
    )

    seen: list[dict[str, Any]] = []

    async def host_handler(grant: CapabilityGrant, operation: str, payload: Any):
        if operation == "generate":
            seen.append(payload)
            return {"response": ChatResponse(content="pong")}
        raise AssertionError(operation)

    client = StdioPluginClient(
        plugin_root,
        python_executable=Path(sys.executable),
        capability_handler=host_handler,
    )
    try:
        await client.start(
            granted_capabilities=CapabilitySet.from_ids("llm.generate"),
        )
        results = [r async for r in client.invoke("whoami", make_event())]
        assert [r.message.text for r in results if r] == ["pong"]
        # The event's UMO was bound ambiently into the generate payload.
        umo = seen[0]["umo"]
        assert umo is not None
        assert umo.platform_id == "platform-1"
        assert umo.session_id == "user-1"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_run_agent_requires_generate_capability(tmp_path: Path) -> None:

    plugin_root = tmp_path / "agent_no_generate"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import MessageEvent, Star, on
from astrbot_plugin.llm import AgentRequest

class TestPlugin(Star):
    @on.command("go")
    async def go(self, event: MessageEvent):
        response = await self.context.llm.run_agent(AgentRequest(input="hi"))
        yield event.plain_result(response.text)
""",
        required_capabilities=("llm.agent",),
    )
    client = StdioPluginClient(
        plugin_root,
        python_executable=Path(sys.executable),
    )
    try:
        await client.start(
            granted_capabilities=CapabilitySet.from_ids("llm.agent"),
        )
        from astrbot_plugin.errors import RemotePluginError

        with pytest.raises(RemotePluginError) as exc_info:
            await anext(client.invoke("go", make_event()))
        assert exc_info.value.code == "CAPABILITY_DENIED"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_run_agent_attaches_ambient_event(tmp_path: Path) -> None:
    from astrbot_plugin.llm import AgentResponse

    plugin_root = tmp_path / "agent_ambient"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import MessageEvent, Star, on
from astrbot_plugin.llm import AgentRequest

class TestPlugin(Star):
    @on.command("go")
    async def go(self, event: MessageEvent):
        response = await self.context.llm.run_agent(AgentRequest(input="hi"))
        yield event.plain_result(response.text)
""",
        required_capabilities=("llm.agent", "llm.generate"),
    )

    seen: list[dict[str, Any]] = []

    async def host_handler(grant: CapabilityGrant, operation: str, payload: Any):
        if operation == "run":
            seen.append(payload)
            return {"response": AgentResponse(text="done")}
        raise AssertionError(operation)

    client = StdioPluginClient(
        plugin_root,
        python_executable=Path(sys.executable),
        capability_handler=host_handler,
    )
    try:
        await client.start(
            granted_capabilities=CapabilitySet.from_ids(
                "llm.agent",
                "llm.generate",
            ),
        )
        results = [r async for r in client.invoke("go", make_event())]
        assert [r.message.text for r in results if r] == ["done"]
        event = seen[0]["event"]
        assert event is not None
        assert event.umo.session_id == "user-1"
        assert seen[0]["tools"] is None
    finally:
        await client.close()
