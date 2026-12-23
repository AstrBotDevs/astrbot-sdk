from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from astrbot_plugin.capabilities import CapabilitySet
from astrbot_plugin.context import PluginRuntimeKind
from astrbot_plugin.errors import (
    CapabilityDenied,
    InvalidHandlerResult,
    InvalidPluginDefinition,
    InvalidRequest,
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
from astrbot_plugin.results import MessageResult, Propagation
from astrbot_plugin.runtime import load_plugin


def write_plugin(
    plugin_root: Path,
    source: str,
    *,
    required: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
) -> None:
    plugin_root.mkdir()
    metadata = {
        "schema_version": 2,
        "name": f"plugin_{plugin_root.name}",
        "desc": "Test plugin",
        "author": "AstrBot",
        "version": "1.0.0",
        "runtime": {
            "api": "sdk",
            "entrypoint": "main:TestPlugin",
        },
        "capabilities": {
            "required": [{"id": item} for item in required],
            "optional": [{"id": item} for item in optional],
        },
    }
    (plugin_root / "metadata.yaml").write_text(
        yaml.safe_dump(metadata),
        encoding="utf-8",
    )
    (plugin_root / "main.py").write_text(source, encoding="utf-8")


def make_event() -> MessageEvent:
    return MessageEvent(
        umo=UMO("platform-1", MessageType.PRIVATE, "user-1"),
        platform=PlatformInfo("platform-1", "webchat"),
        message=IncomingMessage(
            id="message-1",
            chain=MessageChain(Plain("hello")),
            sender=Sender("user-1", "Moon"),
            timestamp=datetime.now(UTC),
            type=MessageType.PRIVATE,
        ),
    )


def test_repository_example_loads() -> None:
    example_root = Path(__file__).parents[1] / "examples" / "hello"

    loaded = load_plugin(example_root)

    assert loaded.metadata.name == "astrbot_plugin_hello_sdk"
    assert loaded.instance.context.plugin.runtime_kind is PluginRuntimeKind.SDK
    assert loaded.get_handler("hello").spec.path == "hello"


@pytest.mark.asyncio
async def test_immediate_reply_requires_an_active_event_and_grant(
    tmp_path: Path,
) -> None:
    root = tmp_path / "reply"
    write_plugin(
        root,
        """
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.command("send")
    async def send(self, event):
        await event.reply("now")

    @on.command("old")
    async def old(self, event):
        yield event.reply("old")
""",
    )
    loaded = load_plugin(root)
    event = make_event()
    with pytest.raises(CapabilityDenied, match="message.send"):
        await anext(loaded.invoke("send", event))
    with pytest.raises(InvalidRequest, match="active message event"):
        await event.reply("late")
    with pytest.raises(InvalidHandlerResult, match="event.chain_result"):
        await anext(loaded.invoke("old", event))


@pytest.mark.asyncio
async def test_loads_plugin_and_preserves_yield_resume_boundary(
    tmp_path: Path,
) -> None:
    plugin_root = tmp_path / "yield_plugin"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star, lifecycle, on
from astrbot_plugin.results import Propagation

class TestPlugin(Star):
    @lifecycle.startup
    async def startup(self):
        self.steps = ["startup"]

    @on.command("hello")
    async def hello(self, event):
        try:
            self.steps.append("before-first")
            yield event.plain_result("first")
            self.steps.append("after-first")
            yield event.plain_result("stop", propagation=Propagation.STOP)
            self.steps.append("after-stop")
        finally:
            self.steps.append("closed")

    @lifecycle.shutdown
    async def shutdown(self, event):
        self.steps.append("shutdown")
""",
    )

    loaded = load_plugin(plugin_root)
    await loaded.start()
    stream = loaded.invoke("hello", make_event())

    first = await anext(stream)
    assert isinstance(first, MessageResult)
    assert first.message.text == "first"
    assert loaded.instance.steps == ["startup", "before-first"]

    second = await anext(stream)
    assert isinstance(second, MessageResult)
    assert second.message.text == "stop"
    assert second.propagation is Propagation.STOP
    assert loaded.instance.steps == [
        "startup",
        "before-first",
        "after-first",
        "closed",
    ]

    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert "after-stop" not in loaded.instance.steps

    await loaded.shutdown()
    assert loaded.instance.steps[-1] == "shutdown"


@pytest.mark.asyncio
async def test_coroutine_message_like_return_is_normalized(
    tmp_path: Path,
) -> None:
    plugin_root = tmp_path / "return_plugin"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.command("ping")
    async def ping(self):
        return "pong"
""",
    )

    loaded = load_plugin(plugin_root)
    result = await anext(loaded.invoke("ping"))

    assert isinstance(result, MessageResult)
    assert result.message == MessageChain(Plain("pong"))


@pytest.mark.asyncio
async def test_command_without_event_keeps_ambient_context(tmp_path: Path) -> None:
    plugin_root = tmp_path / "ambient_command"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.command("greet")
    async def greet(self, name: str, times: int = 1):
        self.seen = self.context._ambient_event(), self.context._ambient_umo()
        return name * times
""",
    )
    loaded = load_plugin(plugin_root)
    event = make_event()
    replies = [r async for r in loaded.invoke("greet", event, name="hi")]
    assert replies[0].message.text == "hi"
    assert loaded.instance.seen == (event, event.umo)
    assert loaded.instance.context._ambient_event() is None
    assert loaded.instance.context._ambient_umo() is None

    replies = [r async for r in loaded.invoke("greet", "ok", 2)]
    assert replies[0].message.text == "okok"
    assert loaded.instance.seen == (None, None)


def test_relative_imports_are_scoped_to_plugin_namespace(tmp_path: Path) -> None:
    plugin_root = tmp_path / "relative_plugin"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star, on
from .helper import VALUE

class TestPlugin(Star):
    @on.command("value")
    async def value(self):
        return VALUE
""",
    )
    (plugin_root / "helper.py").write_text('VALUE = "local"\n', encoding="utf-8")

    loaded = load_plugin(plugin_root)

    assert loaded.get_handler("value").spec.path == "value"


def test_namespace_spec_mirrors_real_package(tmp_path: Path) -> None:
    # Flask/Quart instance-path discovery introspects importlib metadata of the
    # plugin's root module; a spec without origin/search locations breaks it.
    import sys

    from astrbot_plugin.runtime.loader import _install_namespace

    plugin_root = tmp_path / "spec_plugin"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star

class TestPlugin(Star):
    pass
""",
    )

    namespace = _install_namespace(plugin_root)
    spec = sys.modules[namespace].__spec__

    assert spec is not None
    assert list(spec.submodule_search_locations or []) == [str(plugin_root)]
    # No __init__.py: the namespace package convention flask understands.
    assert spec.origin == "namespace"

    (plugin_root / "__init__.py").write_text("", encoding="utf-8")
    sys.modules.pop(namespace, None)

    namespace = _install_namespace(plugin_root)
    spec = sys.modules[namespace].__spec__

    assert spec is not None
    assert spec.origin == str(plugin_root / "__init__.py")


def test_required_capability_must_be_granted(tmp_path: Path) -> None:
    plugin_root = tmp_path / "required_capability"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.message()
    async def message(self, event):
        return None
""",
        required=("message.receive",),
    )

    with pytest.raises(CapabilityDenied, match="message.receive"):
        load_plugin(plugin_root)

    loaded = load_plugin(
        plugin_root,
        granted_capabilities=CapabilitySet.from_ids("message.receive"),
    )
    assert loaded.get_handler("message").spec.required_capability == "message.receive"


def test_denied_optional_capability_disables_handler(tmp_path: Path) -> None:
    plugin_root = tmp_path / "optional_capability"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.command("ping")
    async def ping(self):
        return "pong"

    @on.message()
    async def receive(self, event):
        return None
""",
        optional=("message.receive",),
    )

    loaded = load_plugin(plugin_root)

    assert {item.id for item in loaded.registrations} == {"ping"}


def test_handler_capability_must_be_declared(tmp_path: Path) -> None:
    plugin_root = tmp_path / "undeclared_capability"
    write_plugin(
        plugin_root,
        """
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.message()
    async def receive(self, event):
        return None
""",
    )

    with pytest.raises(InvalidPluginDefinition, match="undeclared"):
        load_plugin(plugin_root)
