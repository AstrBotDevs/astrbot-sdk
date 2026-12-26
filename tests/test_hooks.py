from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin.capabilities import CapabilitySet
from astrbot_plugin.context import PluginInfo, PluginRuntimeKind
from astrbot_plugin.conversations import ImagePart, Message
from astrbot_plugin.errors import CapabilityDenied, InvalidRequest
from astrbot_plugin.hooks import (
    HookWriteError,
    LLMRequest,
    build_stage_dto,
)
from astrbot_plugin.message_components import Plain, UnknownSegment
from astrbot_plugin.messages import MessageChain
from astrbot_plugin.protocol.codec import decode_value, encode_value


async def test_request_is_read_only_and_checks_edits_before_recording() -> None:
    ctx = SimpleNamespace(
        capabilities=CapabilitySet.from_ids("llm.observe"),
        _invoke_capability=AsyncMock(return_value="system"),
    )
    request = build_stage_dto(
        "llm_request",
        {
            "input": Message("user", "hi"),
            "has_prompt": True,
            "input_extra_count": 0,
            "request_id": "r",
            "context_count": 0,
        },
        context=ctx,
    )
    assert isinstance(request, LLMRequest)
    with pytest.raises(AttributeError):
        request.input.content = "bad"
    for field in (
        "input",
        "model",
        "provider_id",
        "context_count",
        "prompt",
        "system_prompt",
        "contexts",
    ):
        with pytest.raises(AttributeError):
            setattr(request, field, "bad")
    with pytest.raises(CapabilityDenied):
        request.set_prompt("bad")
    assert request.input.content == "hi"

    assert await request.get_system_prompt() == "system"
    assert await request.get_system_prompt() == "system"
    ctx._invoke_capability.assert_awaited_once_with(
        "llm.observe", "get_system_prompt", {"request_id": "r"}
    )
    with pytest.raises(CapabilityDenied, match="llm.modify"):
        request.set_system_section("style", "forbidden")
    with pytest.raises(CapabilityDenied, match="llm.modify"):
        request.remove_system_section("style")

    ctx.capabilities = CapabilitySet.from_ids("llm.observe", "llm.modify")
    for message in (
        Message("system", "bad"),
        Message("assistant", "bad", tool_calls=({"name": "bad"},)),
        Message("user", (ImagePart("file:///secret"),)),
        Message("user", " "),
    ):
        with pytest.raises(InvalidRequest):
            request.append_context(message)
    assert request._write_ops() == []


async def test_request_properties_and_history_reflect_edits_during_the_hook() -> None:
    request = LLMRequest(
        context=SimpleNamespace(
            capabilities=CapabilitySet.from_ids("llm.observe", "llm.modify")
        ),
        payload={
            "request_id": "active",
            "input": Message("user", "hi"),
            "has_prompt": True,
            "input_extra_count": 0,
            "context_count": 0,
        },
    )
    assert not hasattr(request, "_ctx")
    assert not hasattr(request, "_streams")
    request.set_provider("new", model="chat")
    assert request.provider_id == "new" and request.model == "chat"
    request.set_model(None)
    assert request.model is None
    request.set_prompt("updated")
    assert request.input == Message("user", "updated")

    first, second = Message("user", "hello"), Message("assistant", "welcome")
    request.append_context(first)
    request.append_context(second)
    assert request.context_count == 2
    assert await request.get_contexts(limit=1, offset=1) == (first,)
    assert [msg async for msg in request.iter_contexts()] == [first, second]

    await request._close()
    with pytest.raises(InvalidRequest, match="hook has ended"):
        request.set_prompt("too late")
    assert request._write_ops()[-1] == {"op": "append_context", "value": second}


async def test_system_sections_read_pending_edits_with_one_lazy_lookup() -> None:
    calls = []

    async def invoke(capability, operation, payload):
        calls.append((capability, operation, payload))
        return [[None, "base", False], ["style", "old", True], [None, "tail", True]]

    request = LLMRequest(
        SimpleNamespace(
            capabilities=CapabilitySet.from_ids("llm.observe", "llm.modify"),
            _invoke_capability=invoke,
        ),
        {
            "request_id": "active",
            "input": Message("user", "hi"),
            "has_prompt": True,
            "input_extra_count": 0,
            "context_count": 0,
        },
    )
    with pytest.raises(InvalidRequest):
        request.set_system_section("style", "字" * 21846)
    with pytest.raises(InvalidRequest):
        request.remove_system_section("other/style")
    request.set_system_section("style", "new")
    assert not calls
    assert await request.get_system_prompt() == "base\n\nnew\n\ntail"
    request.remove_system_section("style")
    assert await request.get_system_prompt() == "base\n\ntail"
    request.set_system_section("style", "last")
    assert await request.get_system_prompt() == "base\n\ntail\n\nlast"
    assert calls == [
        ("llm.observe", "get_system_prompt", {"request_id": "active", "sections": True})
    ]
    assert request._write_ops() == [
        {"op": "set_system_section", "name": "style", "value": "new"},
        {"op": "remove_system_section", "name": "style"},
        {"op": "set_system_section", "name": "style", "value": "last"},
    ]


def test_system_section_limit_only_counts_section_edits() -> None:
    request = LLMRequest(
        SimpleNamespace(
            capabilities=CapabilitySet.from_ids("llm.observe", "llm.modify")
        ),
        {
            "request_id": "active",
            "input": Message("user", "hi"),
            "has_prompt": True,
            "input_extra_count": 0,
            "context_count": 0,
        },
    )
    request.set_prompt("before")
    for _ in range(64):
        request.set_system_section("style", "short")
        request.remove_system_section("style")
    with pytest.raises(InvalidRequest, match="too many"):
        request.set_system_section("style", "long")
    with pytest.raises(InvalidRequest, match="too many"):
        request.remove_system_section("style")
    request.set_prompt("after")
    assert len(request._write_ops()) == 130


async def test_request_close_cancels_background_history_read_and_keeps_edits():
    started, closed = asyncio.Event(), asyncio.Event()

    async def history(*args):
        try:
            started.set()
            await asyncio.Event().wait()
            yield [Message("user", "late")]
        finally:
            closed.set()

    request = LLMRequest(
        SimpleNamespace(
            capabilities=CapabilitySet.from_ids("llm.observe", "llm.modify"),
            _invoke_capability_stream=history,
        ),
        {
            "request_id": "active",
            "input": Message("user", "hi"),
            "has_prompt": True,
            "input_extra_count": 0,
            "context_count": 1,
        },
    )
    request.set_prompt("updated")
    read = asyncio.create_task(request.get_contexts(limit=1))
    await asyncio.wait_for(started.wait(), timeout=2)
    await request._close()
    with pytest.raises(asyncio.CancelledError):
        await read
    assert closed.is_set()
    assert request._write_ops() == [{"op": "set_prompt", "value": "updated"}]


def test_before_tool_call_is_read_only_including_nested_arguments() -> None:
    call = build_stage_dto(
        "tool_call",
        {"name": "search", "description": "Search", "args": {"filters": [{"id": 1}]}},
    )
    assert call.name == "search" and call.args["filters"][0]["id"] == 1
    with pytest.raises(AttributeError):
        call.args = {}
    with pytest.raises(TypeError):
        call.args["filters"] = []
    with pytest.raises(TypeError):
        call.args["filters"][0] = {}
    with pytest.raises(TypeError):
        call.args["filters"][0]["id"] = 2


def test_other_dtos_still_record_assignments() -> None:
    response = build_stage_dto("llm_response", {"content": "old"})
    response.content = "new"
    assert response._write_ops() == [{"field": "content", "op": "set", "value": "new"}]
    with pytest.raises(HookWriteError):
        response.temperature = 0.5


def test_tool_result_metadata_is_read_only_and_content_is_tracked() -> None:
    result = build_stage_dto(
        "tool_result",
        {"name": "search", "description": "Find", "args": {"q": "x"}, "content": "a"},
    )
    assert (result.name, result.description, result.args) == (
        "search",
        "Find",
        {"q": "x"},
    )
    with pytest.raises(HookWriteError):
        result.name = "other"
    result.content = "b"
    assert result._write_ops() == [{"field": "content", "op": "set", "value": "b"}]


def test_observe_only_stages_have_no_dto() -> None:
    assert build_stage_dto("message_sent", {}) is None
    assert build_stage_dto("agent_start", {}) is None


@pytest.mark.parametrize("stage", ["plugin_loaded", "plugin_unloaded"])
@pytest.mark.parametrize(
    ("kind", "expected"),
    [("sdk", PluginRuntimeKind.SDK), ("in_process", PluginRuntimeKind.IN_PROCESS)],
)
def test_plugin_hook_decodes_runtime_kind(
    stage: str, kind: str, expected: PluginRuntimeKind
) -> None:
    dto = build_stage_dto(
        stage,
        {"id": "demo", "name": "Demo", "version": "1.0", "runtime_kind": kind},
    )
    assert isinstance(dto, PluginInfo)
    assert dto.runtime_kind is expected
    # A v1 Host and Runner can upgrade independently.
    wire = encode_value(dto)
    assert wire["value"]["runtime_mode"] == ("isolated" if kind == "sdk" else kind)
    assert decode_value(wire).runtime_kind is expected
    assert build_stage_dto(stage, wire["value"]).runtime_kind is expected


def test_chain_assignment_encodes_segments() -> None:
    dto = build_stage_dto("message_result", {"chain": MessageChain(Plain("a"))})
    dto.chain = [Plain("b"), UnknownSegment(segment_type="Image", data={})]
    ops = dto._write_ops()
    assert ops == [
        {
            "field": "chain",
            "op": "set",
            "value": [
                {"type": "Plain", "text": "b"},
                {"type": "Unknown", "segment_type": "Image", "data": {}},
            ],
        },
    ]


def test_unknown_segment_round_trips_through_hook_payload() -> None:
    chain = MessageChain(
        Plain("hi"),
        UnknownSegment(segment_type="Image", data={"reason": "local"}),
    )
    # The exact host-to-plugin snapshot path used by invoke_hook.
    encoded = encode_value({"chain": chain}, allow_unknown=True)
    decoded = decode_value(encoded)
    assert decoded["chain"] == chain
    ops_dto = build_stage_dto("message_result", decoded)
    # In-place list mutations re-encode the whole chain; unknown segments
    # carried from the snapshot must not break the write ops.
    ops_dto.chain.append(Plain("tail"))
    ops_dto.chain.pop(0)
    ops = ops_dto._write_ops()
    assert ops[0] == {
        "field": "chain",
        "op": "append",
        "value": {"type": "Plain", "text": "tail"},
    }
    assert ops[1]["op"] == "set"
    assert ops[1]["value"] == [
        {"type": "Unknown", "segment_type": "Image", "data": {"reason": "local"}},
        {"type": "Plain", "text": "tail"},
    ]


def test_encode_value_stays_strict_by_default() -> None:
    chain = MessageChain(UnknownSegment(segment_type="Image", data={}))
    with pytest.raises(Exception, match="unsupported outbound message segment"):
        encode_value({"chain": chain})
