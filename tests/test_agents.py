from pathlib import Path

import pytest

from astrbot_plugin.agents import PlainInput, PlainOutput, TurnResult
from astrbot_plugin.capabilities import CapabilitySet
from astrbot_plugin.errors import CapabilityDenied, InvalidRequest
from astrbot_plugin.runtime import StdioPluginClient
from astrbot_plugin.tools import Tool, ToolCallContext
from tests.test_conversations import make_context, make_event, write_plugin


@pytest.mark.asyncio
async def test_created_agent_calls_private_tool_over_stdio(tmp_path: Path) -> None:
    root = tmp_path / "agent"
    write_plugin(
        root,
        """
from astrbot_plugin import Star, on
from astrbot_plugin.agents import PlainInput
from astrbot_plugin.tools import ToolCallContext

async def greet(call: ToolCallContext, name: str) -> str:
    return f"{call.id}: Hello {name}"

class TestPlugin(Star):
    @on.command("go")
    async def go(self, event):
        async with await self.context.agent.create(
            system_prompt="Greet users", tools=[greet], persistent=True
        ) as agent:
            run = await agent.run_turn(input_message=[PlainInput("go")])
            result = await run.result()
        yield event.plain_result(f"{agent.conversation_id}: {result.text}")
""",
        required_capabilities=("agent.run",),
    )
    event = make_event()
    operations = []
    handler_id = ""

    async def host(grant, operation, payload):
        nonlocal handler_id
        assert grant.id == "agent.run"
        operations.append(operation)
        if operation == "create":
            assert payload["umo"] == event.umo and "event" not in payload
            assert payload["system_prompt"] == "Greet users" and payload["persistent"]
            (tool,) = payload["tools"]
            assert tool["definition"].params[0].name == "name"
            handler_id = tool["handler_id"]
            return {"agent_id": "a", "conversation_id": "saved"}
        if operation == "run_created_turn":
            assert payload["agent_id"] == "a"
            assert payload["input_message"] == [PlainInput("go")]
            return "turn"
        if operation == "result":
            assert payload["run_id"] == "turn"
            text = await client.invoke_tool(
                handler_id, ToolCallContext("1"), {"name": "Moon"}
            )
            return TurnResult(content=(PlainOutput(text=text),))
        assert operation == "close" and payload["agent_id"] == "a"

    client = StdioPluginClient(root, capability_handler=host)
    try:
        await client.start(granted_capabilities=CapabilitySet.from_ids("agent.run"))
        results = [r async for r in client.invoke("go", event) if r]
        assert [r.message.text for r in results] == ["saved: 1: Hello Moon"]
        assert operations == ["create", "run_created_turn", "result", "close"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_agent_tool_binding_lifetime_and_scope() -> None:
    class Weather(Tool):
        name = "weather"

        async def call(self, city: str) -> str:
            return city

    tool = Weather()
    ctx = make_context()
    with pytest.raises(CapabilityDenied):
        await ctx.agent.create(tools=[tool])
    assert not ctx.dynamic_tools

    async def host(capability, operation, payload):
        if operation == "create":
            assert payload["provider_id"] == "p" and not payload["persistent"]
            assert payload["tools"][0] == "registered"
            return {"agent_id": "a", "conversation_id": None}
        assert operation == "close"

    ctx = make_context(grants=CapabilitySet.from_ids("agent.run"), invoker=host)
    with pytest.raises(InvalidRequest):
        await ctx.agent.create(tools=[tool, "weather"])
    assert not ctx.dynamic_tools
    async with await ctx.agent.create(
        provider_id="p", tools=["registered", tool]
    ) as agent:
        assert agent.conversation_id is None
        assert list(ctx.dynamic_tools.values()) == [tool.call]
    assert not ctx.dynamic_tools
    await agent.close()
    with pytest.raises(InvalidRequest, match="closed"):
        await agent.run_turn(input_message=[PlainInput("next")])
