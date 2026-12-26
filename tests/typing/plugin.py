"""Type-check the SDK as a plugin author would use it. Run with Pyright."""

from contextlib import aclosing
from typing import TypedDict, assert_type

from astrbot_plugin import UMO, MessageEvent, PluginContext, Star, hooks, on
from astrbot_plugin.agents import PlainInput, RuntimeEvent, TextDelta, TurnResult
from astrbot_plugin.assets import AssetRef
from astrbot_plugin.conversations import AudioPart, ImagePart, Message, TextPart
from astrbot_plugin.llm import ChatChunk, ChatResponse
from astrbot_plugin.message_components import MessageSegment, Plain
from astrbot_plugin.messages import MessageChain, MessageLike
from astrbot_plugin.protocol import JSONValue
from astrbot_plugin.services import SendReceipt, SessionWait, contracts
from astrbot_plugin.tools import Tool, ToolCallContext, ToolRef
from astrbot_plugin.web import WebRequest, WebResponse


class Config(TypedDict):
    greeting: str


class FakeMessages:
    async def send(self, umo: UMO, content: MessageLike) -> SendReceipt:
        return SendReceipt("local-1")


async def notify(messages: contracts.MessageService, target: UMO) -> str:
    return (await messages.send(target, "ready")).message_id


class Plugin(Star[Config]):
    @hooks.llm_request()
    async def before(self, request: hooks.LLMRequest) -> None:
        assert_type(request.input, Message)
        assert_type(request.input.role, str)
        content = request.input.content
        assert_type(content, str | tuple[TextPart | ImagePart | AudioPart, ...] | None)
        if isinstance(content, tuple):
            for part in content:
                if part.type == "text":
                    assert_type(part.text, str)
                else:
                    assert_type(part.source, AssetRef | str)
        assert_type(await request.get_contexts(limit=1), tuple[Message, ...])
        async for message in request.iter_contexts():
            assert_type(message, Message)

    @hooks.llm_response()
    async def after(self, response: hooks.LLMResponse) -> None:
        assert_type(response.content, str | None)
        assert_type(response.reasoning_content, str | None)
        response.content = "updated"

    @hooks.after_tool_call()
    async def tool_result(self, result: hooks.ToolResult) -> None:
        assert_type(result.name, str)
        assert_type(result.content, str)

    @hooks.before_message_send()
    async def sending(self, result: hooks.MessageResult) -> None:
        assert_type(result.chain[0], MessageSegment)
        result.chain = MessageChain(Plain("hello"))
        result.chain.append(Plain("!"))

    @on.command("ask")
    async def ask(self, event: MessageEvent) -> None:
        ctx = self.context
        assert_type(ctx, PluginContext[Config])
        assert_type(self.config["greeting"], str)
        assert_type(ctx.plugin.name, str)
        assert_type(event.message.sender.id, str)
        assert_type(event.get_extra(), dict[str, JSONValue])
        assert_type(event.get_extra("metadata"), JSONValue)
        assert_type(event.plain_result("ok").message, MessageChain)
        question = event.get_message_str()
        assert_type(ctx.llm, contracts.LLMService)
        response = await ctx.llm.generate((Message("user", "hello"), question))
        assert_type(response, ChatResponse)
        assert_type(response.content, str)
        async with aclosing(ctx.llm.stream(question)) as chunks:
            async for chunk in chunks:
                assert_type(chunk, ChatChunk)
                assert_type(chunk.delta, str)
        for conversation in await ctx.conversations.get_conversations():
            assert_type(conversation.cid, str)
        assert_type(await ctx.assets.upload(b"hi"), AssetRef)
        run = await ctx.agent.run_turn(input_message=[PlainInput(question)])
        assert_type(await run.result(), TurnResult)
        async for item in run.events():
            assert_type(item, RuntimeEvent)
            if item.payload.type == "text.delta":
                assert_type(item.payload, TextDelta)
                assert_type(item.payload.text, str)

    async def services(self, event: MessageEvent) -> None:
        ctx = self.context
        assert_type(ctx.messages, contracts.MessageService)
        assert_type(await notify(ctx.messages, event.umo), str)
        assert_type(await notify(FakeMessages(), event.umo), str)
        assert_type(ctx.assets, contracts.AssetService)
        async with ctx.assets.temporary(b"hi") as asset:
            assert_type(asset, AssetRef)
        assert_type(ctx.storage, contracts.PluginStorage)
        assert_type(await ctx.storage.get("key"), JSONValue)
        async for key, value in ctx.storage.iter_items():
            assert_type(key, str)
            assert_type(value, JSONValue)
        async with ctx.sessions.wait(event) as session:
            assert_type(session, SessionWait)
            assert_type(await session.next(), MessageEvent)

    async def register(
        self, tool: Tool, call: ToolCallContext, request: WebRequest
    ) -> None:
        if call.ctx is not None:
            assert_type(await call.ctx.tools.register(tool), ToolRef)

        @self.context.web.route("/hello")
        async def hello(request: WebRequest) -> WebResponse:
            assert_type(request.query.get("count", type=int), int | None)
            return WebResponse.text(request.query.get("name", "world"))

        assert_type(await hello(request), WebResponse)
