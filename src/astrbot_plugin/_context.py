"""Host invocation and event bindings shared by the context's services."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextvars import ContextVar, Token
from typing import Any

from .capabilities import CapabilitySet
from .errors import CapabilityDenied, HostUnavailable, RemoteError, map_remote_error
from .events import UMO, MessageEvent
from .services import contracts

_AMBIENT_UMO: ContextVar[UMO | None] = ContextVar("ambient_umo", default=None)
_AMBIENT_EVENT: ContextVar[tuple[_ContextRuntime, MessageEvent] | None] = ContextVar(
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
    AsyncGenerator[Any, None],
]


class _ContextRuntime:
    """Internal Host calls. PluginContext owns the corresponding data fields."""

    __slots__ = ()

    capabilities: CapabilitySet
    assets: contracts.AssetService
    dynamic_tools: dict[str, Callable[..., Awaitable[Any]]]
    _host_capability_invoker: HostCapabilityInvoker | None
    _host_capability_stream_invoker: HostCapabilityStreamInvoker | None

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
            if event is not None and event._state.source_token:
                return {**payload, "media_source_token": event._state.source_token}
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

    def _bind_ambient_umo(self, umo: UMO | None) -> Token[UMO | None]:
        """Bind a UMO to the current invocation for provider selection."""
        return _AMBIENT_UMO.set(umo)

    def _reset_ambient_umo(self, token: Token[UMO | None]) -> None:
        """Reset the ambient UMO binding."""
        _AMBIENT_UMO.reset(token)

    def _ambient_umo(self) -> UMO | None:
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
    ) -> AsyncGenerator[Any, None]:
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
