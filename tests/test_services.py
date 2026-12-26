from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, get_type_hints

import pytest
import yaml

from astrbot_plugin.capabilities import CapabilityGrant, CapabilitySet
from astrbot_plugin.context import PluginContext, PluginInfo, PluginRuntimeKind
from astrbot_plugin.errors import CapabilityDenied, InvalidRequest, RemotePluginError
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
from astrbot_plugin.runtime import StdioPluginClient
from astrbot_plugin.runtime.loader import load_plugin
from astrbot_plugin.services import contracts


def make_context(
    *,
    grants: CapabilitySet | None = None,
    invoker: Any = None,
    data_dir: Path | None = None,
) -> PluginContext:
    return PluginContext(
        plugin=PluginInfo(
            id="test/plugin",
            name="plugin",
            version="1.0.0",
            runtime_kind=PluginRuntimeKind.SDK,
        ),
        config={},
        logger=__import__("logging").getLogger("test"),
        capabilities=grants or CapabilitySet(),
        data_dir=data_dir or Path("."),
        _host_capability_invoker=invoker,
    )


def test_context_exposes_each_service_through_its_public_protocol() -> None:
    """Catch missing methods when an implementation grows a public API."""
    ctx = make_context()
    interfaces = {
        name: annotation
        for name, annotation in get_type_hints(PluginContext).items()
        if getattr(annotation, "__module__", None) == contracts.__name__
    }
    assert set(interfaces.values()) == {
        getattr(contracts, n) for n in contracts.__all__
    }

    def public_methods(cls: type) -> set[str]:
        return {
            name
            for name, item in vars(cls).items()
            if not name.startswith("_") and callable(item)
        }

    for name, interface in interfaces.items():
        assert Protocol in interface.__bases__
        implementation = type(getattr(ctx, name))
        assert public_methods(interface) == public_methods(implementation), name


@pytest.mark.asyncio
async def test_storage_routes_through_host_capability() -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def invoker(capability: str, operation: str, payload: dict[str, Any]):
        calls.append((capability, operation, payload))
        if operation == "iter_items":
            if payload["after"] is None:
                return {"items": [["answer", 41]], "has_more": True}
            return {"items": [["empty", None]], "has_more": False}
        return {
            "get": {"value": 41},
            "has": {"exists": True},
            "keys": {"keys": ["answer", "empty"]},
            "count": {"count": 2},
        }.get(operation, {})

    ctx = make_context(
        grants=CapabilitySet.from_ids("storage.kv"),
        invoker=invoker,
    )
    await ctx.storage.set("answer", 41)
    assert await ctx.storage.get("answer") == 41
    assert await ctx.storage.has("empty") is True
    assert await ctx.storage.keys() == ["answer", "empty"]
    entries = ctx.storage.iter_items()
    assert await anext(entries) == ("answer", 41)
    assert calls[-1] == ("storage.kv", "iter_items", {"after": None})
    assert [entry async for entry in entries] == [("empty", None)]
    assert await ctx.storage.count() == 2
    await ctx.storage.delete("answer")
    await ctx.storage.clear()
    assert calls == [
        ("storage.kv", "set", {"key": "answer", "value": 41}),
        ("storage.kv", "get", {"key": "answer", "default": None}),
        ("storage.kv", "has", {"key": "empty"}),
        ("storage.kv", "keys", {}),
        ("storage.kv", "iter_items", {"after": None}),
        ("storage.kv", "iter_items", {"after": "answer"}),
        ("storage.kv", "count", {}),
        ("storage.kv", "delete", {"key": "answer"}),
        ("storage.kv", "clear", {}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("next_items", [[], [["", 2]]], ids=["empty", "repeated"])
async def test_storage_iterator_rejects_pages_that_cannot_advance(next_items) -> None:
    async def invoker(capability, operation, payload):
        items = [["", 1]] if payload["after"] is None else next_items
        return {"items": items, "has_more": True}

    ctx = make_context(grants=CapabilitySet.from_ids("storage.kv"), invoker=invoker)
    entries = ctx.storage.iter_items()
    assert await anext(entries) == ("", 1)
    with pytest.raises(InvalidRequest, match="cursor"):
        await anext(entries)


@pytest.mark.asyncio
async def test_storage_is_denied_without_default_grant() -> None:
    ctx = make_context(grants=CapabilitySet())
    with pytest.raises(CapabilityDenied):
        await ctx.storage.get("key")
    with pytest.raises(CapabilityDenied):
        await ctx.storage.clear()


@pytest.mark.asyncio
async def test_personas_require_a_grant_and_preserve_webchat_selection() -> None:
    async def invoker(capability: str, operation: str, payload: dict[str, Any]):
        assert (capability, operation) == ("persona.read", "resolve_selected_persona")
        assert payload == {"umo": "webchat:FriendMessage:1", "platform_name": "webchat"}
        return ["_chatui_default_", None, True]

    with pytest.raises(CapabilityDenied):
        await make_context(invoker=invoker).personas.get_all_personas()
    ctx = make_context(grants=CapabilitySet.from_ids("persona.read"), invoker=invoker)
    assert await ctx.personas.resolve_selected_persona(
        umo="webchat:FriendMessage:1", platform_name="webchat"
    ) == ("_chatui_default_", None, True)


@pytest.mark.asyncio
async def test_messages_send_returns_receipt() -> None:
    async def invoker(capability: str, operation: str, payload: dict[str, Any]):
        assert capability == "message.send"
        assert operation == "send"
        umo = payload["umo"]
        assert isinstance(umo, UMO)
        assert umo.platform_id == "platform-1"
        assert isinstance(payload["message"], MessageChain)
        assert payload["message"].text == "hi"
        return {"message_id": "m-42"}

    ctx = make_context(
        grants=CapabilitySet.from_ids("message.send"),
        invoker=invoker,
    )
    receipt = await ctx.messages.send(
        UMO("platform-1", MessageType.GROUP, "group-1"),
        "hi",
    )
    assert receipt.message_id == "m-42"


@pytest.mark.asyncio
async def test_messages_send_denied_without_grant() -> None:
    ctx = make_context(grants=CapabilitySet.from_ids("storage.kv"))
    with pytest.raises(CapabilityDenied):
        await ctx.messages.send(UMO("p", MessageType.PRIVATE, "s"), "hi")


def write_plugin(
    plugin_root: Path,
    source: str,
    *,
    required_capabilities: tuple[str, ...] = (),
) -> None:
    plugin_root.mkdir()
    (plugin_root / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 2,
                "name": f"plugin_{plugin_root.name}",
                "desc": "service test plugin",
                "author": "AstrBot",
                "version": "1.0.0",
                "runtime": {
                    "api": "sdk",
                    "entrypoint": "main:TestPlugin",
                },
                "capabilities": {
                    "required": [
                        {"id": capability_id} for capability_id in required_capabilities
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (plugin_root / "main.py").write_text(source, encoding="utf-8")


@pytest.mark.parametrize("required", [(), ("session.locale",)])
def test_loader_grants_default_capabilities_and_data_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    required: tuple[str, ...],
) -> None:
    plugin_root = tmp_path / "defaults"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.command("hello")
    async def hello(self):
        return "hi"
""",
        required_capabilities=required,
    )
    monkeypatch.setenv("ASTRBOT_SDK_DATA_DIR", str(tmp_path / "sdk-data"))
    loaded = load_plugin(plugin_root)
    assert loaded.instance.context.capabilities.has("storage.kv")
    assert loaded.instance.context.capabilities.has("session.locale")
    assert not loaded.instance.context.capabilities.has("persona.read")
    expected = tmp_path / "sdk-data" / loaded.metadata.plugin_id.replace("/", "_")
    assert loaded.instance.context.storage.data_dir == expected
    assert expected.is_dir()


def make_event() -> MessageEvent:
    return MessageEvent(
        umo=UMO("platform-1", MessageType.PRIVATE, "user-1"),
        platform=PlatformInfo("platform-1", "webchat"),
        message=IncomingMessage(
            id="message-1",
            chain=MessageChain(Plain("/greet 2")),
            sender=Sender("user-1", "Moon"),
            timestamp=datetime.now(UTC),
            type=MessageType.PRIVATE,
        ),
    )


@pytest.mark.asyncio
async def test_stdio_end_to_end_services_and_typed_params(tmp_path: Path) -> None:
    plugin_root = tmp_path / "services_e2e"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import MessageEvent, Star, on

class TestPlugin(Star):
    @on.command("greet")
    async def greet(self, event: MessageEvent, times: int, prefix: str = "hi"):
        count = await self.context.storage.get("count", 0) + 1
        await self.context.storage.set("count", count)
        for index in range(times):
            yield event.plain_result(
                f"{prefix} {event.message.sender.name} #{count}.{index}"
            )
        await self.context.messages.send(event.umo, "done")
""",
        required_capabilities=("message.send",),
    )

    kv: dict[str, Any] = {}
    sent: list[tuple[UMO, MessageChain]] = []

    async def host_handler(
        grant: CapabilityGrant,
        operation: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if grant.id == "storage.kv":
            if operation == "get":
                return {"value": kv.get(payload["key"], payload.get("default"))}
            if operation == "set":
                kv[payload["key"]] = payload["value"]
                return {}
            if operation == "delete":
                kv.pop(payload["key"], None)
                return {}
        if grant.id == "message.send" and operation == "send":
            sent.append((payload["umo"], payload["message"]))
            return {"message_id": "m-1"}
        raise AssertionError(f"unexpected call: {grant.id} {operation}")

    client = StdioPluginClient(
        plugin_root,
        python_executable=Path(sys.executable),
        capability_handler=host_handler,
    )
    try:
        handshake = await client.start(
            granted_capabilities=CapabilitySet.from_ids("message.send"),
        )
        greet = next(h for h in handshake.handlers if h.id == "greet")
        assert greet.details["params"] == [
            {"name": "times", "type": "int", "required": True, "default": None},
            {"name": "prefix", "type": "str", "required": False, "default": "hi"},
        ]

        results = [
            result async for result in client.invoke("greet", make_event(), times=2)
        ]
        assert [r.message.text for r in results if r is not None] == [
            "hi Moon #1.0",
            "hi Moon #1.1",
        ]
        assert kv == {"count": 1}
        assert len(sent) == 1
        assert sent[0][0].session_id == "user-1"
        assert sent[0][1].text == "done"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stdio_rejects_unsupported_command_param_type(tmp_path: Path) -> None:
    plugin_root = tmp_path / "bad_params"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.command("bad")
    async def bad(self, items: list):
        return "bad"
""",
    )
    client = StdioPluginClient(
        plugin_root,
        python_executable=Path(sys.executable),
    )
    with pytest.raises(RemotePluginError):
        await client.start()
    await client.close()
