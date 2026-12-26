from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from ._context import HostCapabilityInvoker as HostCapabilityInvoker
from ._context import HostCapabilityStreamInvoker as HostCapabilityStreamInvoker
from ._context import _ContextRuntime
from .agents import AgentService
from .capabilities import CapabilitySet
from .conversations import ConversationService
from .decision import DecisionService
from .events import UMO
from .llm import LLMService
from .personas import PersonaService
from .plugin_service import PluginServiceRegistry
from .plugins import PluginRegistryService
from .protocol_registry import register_protocol_dataclass
from .render import RenderService
from .services import (
    AssetService,
    MessageService,
    PluginStorage,
    SessionService,
    contracts,
)
from .tools import ToolService
from .web import WebService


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
class PluginContext[ConfigT](_ContextRuntime):
    """Plugin metadata, typed configuration and services available on Star.context.

    All services are present. A call requiring a missing capability raises
    CapabilityDenied. See services.contracts for the public service interfaces.
    """

    plugin: PluginInfo
    config: ConfigT
    logger: logging.Logger
    capabilities: CapabilitySet
    data_dir: Path = Path(".")
    astrbot_version: str | None = None
    storage: contracts.PluginStorage = field(init=False)
    messages: contracts.MessageService = field(init=False)
    conversations: contracts.ConversationService = field(init=False)
    personas: contracts.PersonaService = field(init=False)
    assets: contracts.AssetService = field(init=False)
    plugins: contracts.PluginRegistryService = field(init=False)
    service: contracts.PluginServiceRegistry = field(init=False)
    t2i: contracts.RenderService = field(init=False)
    sessions: contracts.SessionService = field(init=False)
    tools: contracts.ToolService = field(init=False)
    agent: contracts.AgentService = field(init=False)
    decision: contracts.DecisionService = field(init=False)
    llm: contracts.LLMService = field(init=False)
    web: contracts.WebService = field(init=False)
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
        if event and event._state.source_token and event.umo == umo:
            payload["source_token"] = event._state.source_token
        return await self._invoke_capability("session.locale", "get", payload)
