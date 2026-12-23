from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from astrbot_plugin.capabilities import CapabilitySet
from astrbot_plugin.context import PluginContext, PluginInfo, PluginRuntimeKind
from astrbot_plugin.errors import (
    HostUnavailable,
    InvalidRequest,
    NotFound,
    RemoteHostError,
)
from astrbot_plugin.events import (
    UMO,
    IncomingMessage,
    MessageEvent,
    MessageType,
    PlatformInfo,
    Sender,
)
from astrbot_plugin.message_components import Plain
from astrbot_plugin.messages import MessageChain
from astrbot_plugin.services.sessions import (
    DefaultSessionFilter,
    SenderSessionFilter,
    SessionFilter,
    SessionService,
    _Waiter,
)


def make_event(text: str = "hello", sender_id: str = "42") -> MessageEvent:
    return MessageEvent(
        umo=UMO(
            platform_id="platform-1",
            message_type=MessageType.GROUP,
            session_id="group-1",
        ),
        platform=PlatformInfo("platform-1", "aiocqhttp"),
        message=IncomingMessage(
            id="message-1",
            chain=MessageChain(Plain(text)),
            sender=Sender(id=sender_id, name="Moon"),
            timestamp=datetime.now(UTC),
            type=MessageType.GROUP,
        ),
    )


class _Host:
    """Fake Host invoker recording capability calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.rearm_error: Exception | None = None

    async def __call__(self, capability: str, operation: str, payload: dict[str, Any]):
        self.calls.append((capability, operation, payload))
        if operation == "rearm" and self.rearm_error is not None:
            raise self.rearm_error
        return {"ok": True}


def make_service(
    host: _Host | None = None,
    *,
    grants: tuple[str, ...] = ("message.wait", "message.send"),
) -> tuple[PluginContext, SessionService]:
    ctx = PluginContext(
        plugin=PluginInfo(
            id="test/plugin",
            name="plugin",
            version="1.0.0",
            runtime_kind=PluginRuntimeKind.SDK,
        ),
        config={},
        logger=__import__("logging").getLogger("test"),
        capabilities=CapabilitySet.from_ids(*grants),
        data_dir=Path("."),
        _host_capability_invoker=host,
    )
    return ctx, ctx.sessions


def test_default_filter_scopes_to_umo() -> None:
    event = make_event()
    session_filter = DefaultSessionFilter()
    assert session_filter.umo_scoped is True
    assert session_filter.filter(event) == "platform-1:group:group-1"


def test_sender_filter_appends_sender() -> None:
    event = make_event(sender_id="99")
    session_filter = SenderSessionFilter()
    assert session_filter.umo_scoped is True
    assert session_filter.filter(event) == "platform-1:group:group-1:99"


def test_custom_filter_defaults_to_unscoped() -> None:
    class _Custom(SessionFilter):
        def filter(self, event: MessageEvent) -> str:
            return "custom"

    assert _Custom().umo_scoped is False


@pytest.mark.asyncio
async def test_wait_registers_with_host_payload() -> None:
    host = _Host()
    _, sessions = make_service(host)
    event = make_event()

    async with sessions.wait(event, timeout=30) as session:
        assert session is not None

    register = host.calls[0]
    assert register[0] == "message.wait"
    assert register[1] == "register"
    payload = register[2]
    assert payload["key"] == "platform-1:group:group-1"
    assert payload["timeout"] == 30.0
    assert payload["umo_scoped"] is True
    assert payload["match"] == "umo"
    assert host.calls[-1][1] == "stop"


@pytest.mark.asyncio
async def test_custom_filter_subclass_keeps_runner_matching() -> None:
    class Extended(DefaultSessionFilter):
        def filter(self, event: MessageEvent) -> str:
            return event.get_message_str()

    host = _Host()
    _, sessions = make_service(host)
    async with sessions.wait(make_event(), filter=Extended()):
        assert "match" not in host.calls[0][2]
        assert sessions._consider(make_event("other")) == []


@pytest.mark.asyncio
async def test_cancel_during_registration_releases_claim() -> None:
    started = asyncio.Event()

    class BlockingHost(_Host):
        async def __call__(self, capability, operation, payload):
            await super().__call__(capability, operation, payload)
            if operation == "register":
                started.set()
                await asyncio.Future()

    host = BlockingHost()
    _, sessions = make_service(host)
    task = asyncio.create_task(sessions.wait(make_event()).__aenter__())
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not sessions._waiters
    assert [op for _, op, _ in host.calls] == ["register", "stop"]
    assert host.calls[0][2]["waiter_id"] == host.calls[1][2]["waiter_id"]


@pytest.mark.asyncio
async def test_wait_requires_an_event() -> None:
    _, sessions = make_service(_Host())
    with pytest.raises(InvalidRequest):
        sessions.wait()


@pytest.mark.asyncio
async def test_wait_rejects_non_positive_timeout() -> None:
    _, sessions = make_service(_Host())
    with pytest.raises(InvalidRequest):
        sessions.wait(make_event(), timeout=0)


@pytest.mark.asyncio
async def test_wait_uses_ambient_event_by_default() -> None:
    host = _Host()
    ctx, sessions = make_service(host)
    event = make_event()
    token = ctx._bind_ambient_event(event)
    try:
        wait = sessions.wait(timeout=5)
        assert wait._event is event
    finally:
        ctx._reset_ambient_event(token)


@pytest.mark.asyncio
async def test_consider_matches_by_filter_key() -> None:
    host = _Host()
    _, sessions = make_service(host)
    event = make_event()

    async with sessions.wait(event, filter=SenderSessionFilter()):
        assert host.calls[0][2]["match"] == "sender"
        assert host.calls[0][2]["sender_id"] == event.message.sender.id
        waiter_id = next(iter(sessions._waiters))
        matched = sessions._consider(make_event(sender_id="42"))
        assert matched == [
            {"waiter_id": waiter_id, "key": "platform-1:group:group-1:42"}
        ]
        # A different sender must not match the sender-scoped waiter.
        assert sessions._consider(make_event(sender_id="7")) == []


@pytest.mark.asyncio
async def test_consider_treats_failing_filter_as_non_match() -> None:
    _, sessions = make_service(_Host())

    class _Broken(SessionFilter):
        def filter(self, event: MessageEvent) -> str:
            raise RuntimeError("boom")

    # Register the waiter manually because the filter never produces a key.
    sessions._waiters["w1"] = _Waiter(
        id="w1",
        key="k",
        filter=_Broken(),
        timeout=1.0,
        queue=asyncio.Queue(),
    )
    assert sessions._consider(make_event()) == []


@pytest.mark.asyncio
async def test_next_returns_delivered_event_without_rearm_when_queued() -> None:
    class EarlyReplyHost(_Host):
        async def __call__(self, capability, operation, payload):
            if operation == "register":
                sessions._deliver(payload["waiter_id"], make_event(text="answer"))
            return await super().__call__(capability, operation, payload)

    host = EarlyReplyHost()
    _, sessions = make_service(host)
    event = make_event()

    async with sessions.wait(event) as session:
        waiter_id = next(iter(sessions._waiters))
        got = await asyncio.wait_for(session.next(), timeout=1)
        assert got.get_message_str() == "answer"
    # register + stop only; the queued event must not trigger a rearm call.
    assert [call[1] for call in host.calls] == ["register", "stop"]
    with pytest.raises(NotFound):
        sessions._deliver(waiter_id, make_event(text="late"))


@pytest.mark.asyncio
async def test_next_rearms_host_clock_with_override() -> None:
    host = _Host()
    _, sessions = make_service(host)
    event = make_event()

    async with sessions.wait(event, timeout=30) as session:
        waiter_id = next(iter(sessions._waiters))
        task = asyncio.create_task(session.next(timeout=2))
        await asyncio.sleep(0)
        sessions._deliver(waiter_id, make_event(text="answer"))
        await task
    rearm = host.calls[1]
    assert rearm[1] == "rearm"
    assert rearm[2]["timeout"] == 2


@pytest.mark.asyncio
async def test_next_raises_timeout_on_host_timeout_push() -> None:
    host = _Host()
    _, sessions = make_service(host)
    event = make_event()

    async with sessions.wait(event) as session:
        waiter_id = next(iter(sessions._waiters))
        sessions._timeout(waiter_id)
        with pytest.raises(NotFound):
            sessions._deliver(waiter_id, make_event(text="late"))
        with pytest.raises(TimeoutError):
            await session.next()


@pytest.mark.asyncio
async def test_next_maps_expired_rearm_to_timeout() -> None:
    host = _Host()
    host.rearm_error = RemoteHostError("NOT_FOUND", "waiter gone")
    _, sessions = make_service(host)
    event = make_event()

    async with sessions.wait(event) as session:
        waiter_id = next(iter(sessions._waiters))
        with pytest.raises(TimeoutError):
            await session.next()
        with pytest.raises(NotFound):
            sessions._deliver(waiter_id, make_event(text="late"))


@pytest.mark.asyncio
async def test_fail_all_unblocks_waiters() -> None:
    host = _Host()
    _, sessions = make_service(host)
    event = make_event()

    async with sessions.wait(event) as session:
        waiter_id = next(iter(sessions._waiters))
        sessions._fail_all(HostUnavailable("host gone"))
        with pytest.raises(NotFound):
            sessions._deliver(waiter_id, make_event(text="late"))
        with pytest.raises(HostUnavailable):
            await session.next()


@pytest.mark.asyncio
async def test_ask_sends_message_then_waits() -> None:
    host = _Host()
    _, sessions = make_service(host)
    event = make_event()

    async with sessions.wait(event) as session:
        waiter_id = next(iter(sessions._waiters))
        task = asyncio.create_task(session.ask("question?"))
        await asyncio.sleep(0)
        sessions._deliver(waiter_id, make_event(text="reply"))
        got = await task
        assert got.get_message_str() == "reply"

    operations = [call[1] for call in host.calls if call[0] == "message.send"]
    assert operations == ["send"]
