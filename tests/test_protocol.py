from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from importlib.resources import files
from typing import get_type_hints

import pytest

from astrbot_plugin.assets import AssetRef
from astrbot_plugin.errors import InvalidRequest
from astrbot_plugin.events import (
    UMO,
    CommandInvocation,
    IncomingMessage,
    MessageEvent,
    MessageType,
    PlatformInfo,
    Sender,
    SenderRole,
)
from astrbot_plugin.message_components import (
    At,
    AtAll,
    Image,
    Node,
    Nodes,
    Plain,
    Reply,
    UnknownSegment,
)
from astrbot_plugin.messages import MessageChain
from astrbot_plugin.protocol import (
    MAX_FRAME_BYTES,
    AckFrame,
    RequestFrame,
    decode_frame,
    decode_message_chain,
    decode_message_event,
    decode_result,
    encode_frame,
    encode_message_chain,
    encode_message_event,
    encode_result,
)
from astrbot_plugin.protocol_registry import _PROTOCOL_DATACLASSES
from astrbot_plugin.results import MessageResult, Propagation


def test_sdk_ships_inline_types() -> None:
    assert files("astrbot_plugin").joinpath("py.typed").is_file()


def test_protocol_field_types_resolve_at_runtime() -> None:
    # The codec evaluates annotations even for fields not present on the wire.
    for cls in _PROTOCOL_DATACLASSES.values():
        get_type_hints(cls)


def make_event() -> MessageEvent:
    return MessageEvent(
        umo=UMO("platform-1", MessageType.GROUP, "group-1"),
        platform=PlatformInfo("platform-1", "aiocqhttp"),
        message=IncomingMessage(
            id="message-1",
            chain=MessageChain(
                Plain("hello"),
                At("42", "Moon"),
                AtAll(),
                Reply(
                    "previous",
                    chain=(
                        Image(AssetRef("quoted-image")),
                        Reply("older"),
                        UnknownSegment("PlatformCard", {"id": "quoted-card"}),
                    ),
                ),
                Image(AssetRef("asset-1", media_type="image/png")),
                Nodes([Node("42", [Plain("nested")], "Moon")]),
                UnknownSegment("PlatformCard", {"id": "card-1"}),
            ),
            sender=Sender("42", "Moon"),
            timestamp=datetime.now(UTC),
            type=MessageType.GROUP,
            role=SenderRole.ADMIN,
        ),
        command=CommandInvocation("hello", {"count": 2}),
        is_wake=True,
    )


@pytest.mark.parametrize(
    "frame",
    [
        RequestFrame("request-1", "initialize", {"versions": [1]}),
        RequestFrame("request-2", "invoke", {}, invocation_id="f61a"),
        AckFrame("request-1", 2),
    ],
)
def test_protocol_frame_round_trip(frame: object) -> None:
    assert decode_frame(encode_frame(frame)) == frame


@pytest.mark.parametrize(
    ("text", "core_text", "omitted"),
    [
        ("字" * 32, "字" * 32, False),
        ("字" * 33, "字" * 33, True),
        ("/" + "字" * 33, "字" * 33, False),
    ],
    ids=["threshold", "identical", "wake-prefix-removed"],
)
def test_event_omits_only_long_text_matching_the_chain(
    text: str, core_text: str, omitted: bool
) -> None:
    event = make_event()
    chain = MessageChain(Plain(text[:1]), At("42"), Plain(text[1:]))
    message = replace(event.message, chain=chain)
    event = replace(event, message=message, _message_str=core_text)

    payload = encode_message_event(event)
    assert ("message_str" not in payload) is omitted
    decoded = decode_message_event(payload)
    assert decoded.get_message_str() == core_text
    assert decoded.message == event.message
    assert decoded.umo == event.umo
    assert decoded.command == event.command


@pytest.mark.parametrize("core_text", [None, "hello @Moon", ""])
def test_message_event_round_trip(core_text: str | None) -> None:
    event = replace(make_event(), _message_str=core_text)
    if core_text is not None:
        # Routing can change without changing the originating message.
        event = replace(event, umo=UMO("routed", MessageType.PRIVATE, "user-1"))

    payload = encode_message_event(event)
    assert payload["message_str"] == core_text
    if core_text is None:
        del payload["message_str"]
        del payload["platform_id"]
        del payload["message_type"]
    decoded = decode_message_event(payload)

    assert decoded == event
    assert decoded.message.chain.text == "hello"
    assert decoded.message.id == "message-1"
    assert decoded.message.sender.id == "42"
    assert decoded.message.role is SenderRole.ADMIN
    assert decoded.message.type is MessageType.GROUP
    assert decoded.platform.id == "platform-1"
    assert decoded.platform.type == "aiocqhttp"
    assert decoded.get_message_str() == ("hello" if core_text is None else core_text)


def test_event_extras_are_plain_json_and_only_set_extra_tracks_writes() -> None:
    event = make_event()
    metadata = {"$type": "custom", "value": [1]}
    event.set_extra("agent_metadata", metadata)
    metadata["value"].append(2)
    event.get_extra("agent_metadata")["value"].append(3)
    assert event.get_extra("missing", "default") == "default"
    assert event.get_extra("agent_metadata") == {"$type": "custom", "value": [1]}
    with pytest.raises(ValueError, match="JSON serializable"):
        event.set_extra("invalid", float("nan"))
    payload = encode_message_event(event)
    decoded = decode_message_event(payload)
    assert decoded.get_extra() == {"agent_metadata": {"$type": "custom", "value": [1]}}
    assert decoded._extra_writes == {}


def test_message_result_round_trip() -> None:
    result = MessageResult(
        propagation=Propagation.STOP,
        message=MessageChain(Plain("done")),
        quote=True,
    )

    assert decode_result(encode_result(result)) == result


def test_unknown_segment_is_inbound_only() -> None:
    chain = MessageChain(UnknownSegment("PlatformCard", {"id": "card-1"}))

    with pytest.raises(InvalidRequest, match="unsupported outbound"):
        encode_message_chain(chain)

    encoded = encode_message_chain(chain, allow_unknown=True)
    assert encoded[0]["type"] == "Unknown"
    quoted = MessageChain(Reply("original", chain=tuple(chain)))
    assert encode_message_chain(quoted, allow_unknown=True)[0]["chain"] == encoded
    assert "chain" not in encode_message_chain(quoted)[0]


def test_reply_chain_rejects_malformed_and_unbounded_nesting() -> None:
    quote = {"type": "Reply", "id": "previous"}
    assert decode_message_chain([quote])[0].chain == ()
    with pytest.raises(InvalidRequest, match="invalid message segment"):
        decode_message_chain([{**quote, "chain": [None]}])
    for _ in range(100):
        quote = {"type": "Reply", "id": "previous", "chain": [quote]}
    with pytest.raises(InvalidRequest, match="nesting limit"):
        decode_message_chain([quote])


def test_local_media_requires_asset_upload() -> None:
    with pytest.raises(InvalidRequest, match="must be uploaded"):
        encode_message_chain(MessageChain(Image.from_file("image.png")))


def test_invalid_frame_is_rejected() -> None:
    with pytest.raises(InvalidRequest):
        decode_frame(b'{"type":"ack","id":"call","sequence":0}\n')


def test_oversized_frame_is_rejected_before_json_parsing() -> None:
    with pytest.raises(InvalidRequest, match="size limit"):
        decode_frame(b"x" * (MAX_FRAME_BYTES + 1))
