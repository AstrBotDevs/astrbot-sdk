from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from .agents import AgentService
from .capabilities import CapabilitySet
from .conversations import ConversationService
from .decision import DecisionService
from .errors import CapabilityDenied, HostUnavailable, RemoteError, map_remote_error
from .events import UMO, MessageEvent
from .llm import LLMService
from .personas import PersonaService
from .plugin_service import PluginServiceRegistry
from .plugins import PluginRegistryService
from .protocol_registry import register_protocol_dataclass
from .render import RenderService
from .services import AssetService, MessageService, PluginStorage, SessionService
from .tools import ToolService
from .web import WebService

_AMBIENT_UMO: ContextVar[Any] = ContextVar("ambient_umo", default=None)
_AMBIENT_EVENT: ContextVar[tuple[PluginContext, MessageEvent] | None] = ContextVar(
    "ambient_event", default=None
)

_EVENT_MEDIA_CAPABILITIES = frozenset(
    {
        "agent.run",
        "llm.agent",
        "llm.generate",
        "speech.transcribe",
        "conversation.write",
        "message.send",
    }
)
_EVENT_MEDIA_OPERATIONS = frozenset(
    {
        ("assets.transfer", "stat"),
        ("assets.transfer", "read"),
        ("assets.transfer", "retain"),
        ("assets.transfer", "release"),
        ("message.wait", "register"),
    }
)

HostCapabilityInvoker = Callable[
    [str, str, Mapping[str, Any]],
    Awaitable[Any],
]
HostCapabilityStreamInvoker = Callable[
    [str, str, Mapping[str, Any]],
    AsyncIterator[Any],
]


class PluginRuntimeKind(StrEnum):
    """Runtime responsible for a plugin, independent of its transport."""

    IN_PROCESS = "in_process"
    SDK = "sdk"


@register_protocol_dataclass
@dataclass(frozen=True, slots=True)
class PluginInfo:
    id: str
    name: str
    version: str
    runtime_kind: PluginRuntimeKind
    author: str | None = None
    desc: str | None = None
    activated: bool = True


@dataclass(slots=True)
class PluginContext[ConfigT]:
    plugin: PluginInfo
    config: ConfigT
    logger: logging.Logger
    capabilities: CapabilitySet
    data_dir: Path = Path(".")
    astrbot_version: str | None = None
    storage: PluginStorage = field(init=False)
    messages: MessageService = field(init=False)
    conversations: ConversationService = field(init=False)
    personas: PersonaService = field(init=False)
    assets: AssetService = field(init=False)
    plugins: PluginRegistryService = field(init=False)
    service: PluginServiceRegistry = field(init=False)
    t2i: RenderService = field(init=False)
    sessions: SessionService = field(init=False)
    tools: ToolService = field(init=False)
    agent: AgentService = field(init=False)
    decision: DecisionService = field(init=False)
    llm: LLMService = field(init=False)
    web: WebService = field(init=False)
    _host_capability_invoker: HostCapabilityInvoker | None = field(
        default=None,
        repr=False,
    )
    _host_capability_stream_invoker: HostCapabilityStreamInvoker | None = field(
        default=None,
        repr=False,
    )
    dynamic_tools: dict[str, Callable[..., Awaitable[Any]]] = field(
        default_factory=dict,
        repr=False,
    )

    def __post_init__(self) -> None:
        # Build stable Host service facades. Services never disappear from the
        # context; missing grants surface as CapabilityDenied at call time.
        self.storage = PluginStorage(self, self.data_dir)
        self.messages = MessageService(self)
        self.conversations = ConversationService(self)
        self.personas = PersonaService(self)
        self.assets = AssetService(self)
        self.plugins = PluginRegistryService(self)
        self.service = PluginServiceRegistry(self)
        self.t2i = RenderService(self)
        self.sessions = SessionService(self)
        self.tools = ToolService(self)
        self.agent = AgentService(self)
        self.decision = DecisionService(self)
        self.llm = LLMService(self)
        self.web = WebService(self)

    async def get_locale(self, umo: UMO | None = None) -> str:
        """Resolve the bot reply language for this session or the default profile."""
        if umo is None:
            umo = self._ambient_umo()
        payload: dict[str, Any] = {"umo": umo}
        event = self._ambient_event()
        if event and event._source_token and event.umo == umo:
            payload["source_token"] = event._source_token
        return await self._invoke_capability("session.locale", "get", payload)

    def _register_dynamic_tool(
        self,
        handler_id: str,
        handler: Callable[..., Awaitable[Any]],
    ) -> None:
        """Register one dynamic tool handler on this context."""
        self.dynamic_tools[handler_id] = handler

    def _unregister_dynamic_tool(self, handler_id: str) -> None:
        """Remove one dynamic tool handler from this context."""
        self.dynamic_tools.pop(handler_id, None)

    def _with_media_source(
        self, capability_id: str, operation: str, payload: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Attach the caller's media scope independently of the target event."""
        if (
            capability_id in _EVENT_MEDIA_CAPABILITIES
            or (capability_id, operation) in _EVENT_MEDIA_OPERATIONS
        ):
            event = self._ambient_event()
            if event is not None and event._source_token:
                return {**payload, "media_source_token": event._source_token}
        return payload

    async def _invoke_capability(
        self,
        capability_id: str,
        operation: str,
        payload: Mapping[str, Any],
    ) -> Any:
        """Invoke a Host capability for an SDK service implementation.

        Args:
            capability_id: Capability required by the operation.
            operation: Operation within the capability namespace.
            payload: Operation input DTOs.

        Returns:
            Decoded Host response.

        Raises:
            CapabilityDenied: The plugin was not granted the capability.
            HostUnavailable: No Host invocation channel is available.
        """
        if not self.capabilities.has(capability_id):
            raise CapabilityDenied(f"capability was not granted: {capability_id}")
        if self._host_capability_invoker is None:
            raise HostUnavailable("Host capability channel is unavailable")
        try:
            return await self._host_capability_invoker(
                capability_id,
                operation,
                self._with_media_source(capability_id, operation, payload),
            )
        except RemoteError as exc:
            raise map_remote_error(exc) from exc

    def _bind_ambient_umo(self, umo: Any) -> Token:
        """Bind a UMO to the current invocation for provider selection."""
        return _AMBIENT_UMO.set(umo)

    def _reset_ambient_umo(self, token: Token) -> None:
        """Reset the ambient UMO binding."""
        _AMBIENT_UMO.reset(token)

    def _ambient_umo(self) -> Any:
        """Return the UMO bound to the current invocation, if any."""
        return _AMBIENT_UMO.get()

    def _bind_ambient_event(self, event: MessageEvent | None) -> Token:
        """Bind the live context without putting a client on the event snapshot."""
        return _AMBIENT_EVENT.set((self, event) if event is not None else None)

    def _reset_ambient_event(self, token: Token) -> None:
        """Reset the ambient event binding."""
        _AMBIENT_EVENT.reset(token)

    def _ambient_event(self) -> MessageEvent | None:
        """Return the event bound to the current invocation, if any."""
        binding = _AMBIENT_EVENT.get()
        return binding[1] if binding is not None and binding[0] is self else None

    def _invoke_capability_stream(
        self,
        capability_id: str,
        operation: str,
        payload: Mapping[str, Any],
    ) -> AsyncIterator[Any]:
        """Invoke a Host capability as a flow-controlled stream.

        Args:
            capability_id: Capability required by the operation.
            operation: Operation within the capability namespace.
            payload: Operation input DTOs.

        Returns:
            Async iterator of decoded Host stream items.

        Raises:
            CapabilityDenied: The plugin was not granted the capability.
            HostUnavailable: No Host streaming channel is available.
        """
        if not self.capabilities.has(capability_id):
            raise CapabilityDenied(f"capability was not granted: {capability_id}")
        if self._host_capability_stream_invoker is None:
            raise HostUnavailable("Host capability streaming channel is unavailable")
        return self._host_capability_stream_invoker(
            capability_id,
            operation,
            self._with_media_source(capability_id, operation, payload),
        )
