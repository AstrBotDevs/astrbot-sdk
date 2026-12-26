from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from astrbot_plugin.assets import AssetRef
from astrbot_plugin.events import (
    UMO,
    IncomingMessage,
    MessageEvent,
    MessageType,
    PlatformInfo,
    Sender,
)
from astrbot_plugin.message_components import At, Image, Plain, Record
from astrbot_plugin.messages import MessageChain, to_message_chain
from astrbot_plugin.results import MessageResult, Propagation


def make_event() -> MessageEvent:
    return MessageEvent(
        umo=UMO(
            platform_id="platform-1",
            message_type=MessageType.GROUP,
            session_id="group-1",
        ),
        platform=PlatformInfo("platform-1", "aiocqhttp"),
        message=IncomingMessage(
            id="message-1",
            chain=MessageChain(Plain("hello"), At("42")),
            sender=Sender(id="42", name="Moon"),
            timestamp=datetime.now(UTC),
            type=MessageType.GROUP,
        ),
    )


def test_message_chain_preserves_segments_and_plain_text() -> None:
    chain = MessageChain(Plain("a"), At("42"), Plain("b"))

    assert tuple(chain) == (Plain("a"), At("42"), Plain("b"))
    assert chain.text == "ab"


def test_message_like_converts_to_immutable_chain() -> None:
    assert to_message_chain("hello") == MessageChain(Plain("hello"))
    assert to_message_chain([Plain("a"), At("42")]) == MessageChain(
        Plain("a"),
        At("42"),
    )


def test_event_results_and_stop() -> None:
    event = make_event()

    assert event.plain_result("hello", quote=True) == MessageResult(
        message=MessageChain(Plain("hello")), quote=True
    )
    assert event.chain_result(
        [At("42"), Plain("hello")], quote=True, propagation=Propagation.STOP
    ) == MessageResult(
        message=MessageChain(At("42"), Plain("hello")),
        quote=True,
        propagation=Propagation.STOP,
    )
    assert event.stop().propagation is Propagation.STOP
    assert event.message.type is MessageType.GROUP
    assert event.get_message_str() == "hello"


def test_event_replacement_preserves_snapshot_and_resets_pending_writes() -> None:
    event = replace(
        make_event(),
        _source_token="host-token",
        _extra={"key": "snapshot"},
        _message_str="",
    )
    event.set_extra("key", "pending")
    next_event = replace(event, _source_token="next-token")

    assert next_event == event
    assert next_event._source_token == "next-token"
    assert event._source_token == "host-token"
    assert event.get_extra("key") == "pending"
    assert next_event.get_extra("key") == "snapshot"
    assert next_event._extra_writes == {}
    assert next_event.get_message_str() == ""
    assert replace(next_event, _message_str=None).get_message_str() == "hello"
    assert next_event != replace(next_event, _extra={})
    assert "host-token" not in repr(event)
    with pytest.raises(FrozenInstanceError):
        setattr(event, "is_wake", True)


def test_event_accepts_legacy_positional_snapshot_arguments() -> None:
    base = make_event()
    event = MessageEvent(
        base.umo, base.message, base.platform, None, True, "host", {"key": 1}, "text"
    )
    assert event.is_wake
    assert event._source_token == "host"
    assert event.get_extra() == {"key": 1}
    assert event.get_message_str() == "text"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("pic.png", Path("pic.png")),
        (Path("pic.png"), Path("pic.png")),
        ("https://example.org/pic.png", "https://example.org/pic.png"),
        (b"png", b"png"),
        (AssetRef("pic"), AssetRef("pic")),
    ],
)
def test_image_result_preserves_remote_sources_and_normalizes_paths(
    source, expected
) -> None:
    assert make_event().image_result(
        source, quote=True, propagation=Propagation.STOP
    ) == MessageResult(
        message=MessageChain(Image(expected)), quote=True, propagation=Propagation.STOP
    )


def test_record_keeps_runner_local_source() -> None:
    record = Record.from_file("voice.wav", media_type="audio/wav")

    assert str(record.source) == "voice.wav"
    assert record.media_type == "audio/wav"
