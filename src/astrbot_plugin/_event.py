"""Host snapshot, per-invocation writes and delivery for MessageEvent."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TypedDict, Unpack

from . import events
from .errors import CapabilityDenied, InvalidRequest
from .messages import MessageLike, to_message_chain
from .protocol_registry import JSONValue


@dataclass(frozen=True, slots=True, repr=False)
class _EventState:
    """The Host reference and pending writes do not affect snapshot equality."""

    source_token: str | None = field(default=None, compare=False)
    extra: dict[str, JSONValue] = field(default_factory=dict)
    message_str: str | None = None
    extra_writes: dict[str, JSONValue] = field(
        default_factory=dict, init=False, compare=False
    )

    def get_extra(self, key: str | None, default: Any) -> Any:
        if key is None:
            return deepcopy({**self.extra, **self.extra_writes})
        if key in self.extra_writes:
            return deepcopy(self.extra_writes[key])
        if key in self.extra:
            return deepcopy(self.extra[key])
        return default

    def set_extra(self, key: str, value: JSONValue) -> None:
        if not isinstance(key, str):
            raise TypeError("event extra keys must be strings")
        try:
            self.extra_writes[key] = json.loads(json.dumps(value, allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise ValueError("event extra values must be JSON serializable") from exc

    def get_message_str(self, message: events.IncomingMessage) -> str:
        return message.chain.text if self.message_str is None else self.message_str

    async def reply(
        self, event: events.MessageEvent, content: MessageLike, *, quote: bool
    ) -> None:
        from ._context import _AMBIENT_EVENT
        from .services.assets import prepare_outbound_chain

        binding = _AMBIENT_EVENT.get()
        if binding is None or binding[1] is not event:
            raise InvalidRequest("reply requires the active message event")
        ctx = binding[0]
        if not ctx.capabilities.has("message.send"):
            raise CapabilityDenied("message.send was not granted")
        if not self.source_token:
            raise InvalidRequest("reply requires an active Host event")
        chain = await prepare_outbound_chain(
            to_message_chain(content), ctx.assets, lifetime="event"
        )
        await ctx._invoke_capability(
            "message.send",
            "reply",
            {"source_token": self.source_token, "message": chain, "quote": quote},
        )


class _SnapshotFields(TypedDict, total=False):
    _source_token: str | None
    _extra: dict[str, JSONValue]
    _message_str: str | None


@dataclass(frozen=True, slots=True, init=False, kw_only=True)
class _EventCompatibility:
    """Preserve the v1 constructor and field access used by Core and Runner."""

    _state: _EventState = field(repr=False)

    def __init__(
        self,
        umo: events.UMO,
        message: events.IncomingMessage,
        platform: events.PlatformInfo,
        command: events.CommandInvocation | None = None,
        is_wake: bool = False,
        *snapshot: Any,
        _state: _EventState | None = None,
        **fields: Unpack[_SnapshotFields],
    ) -> None:
        # dataclasses.replace(event, ...) supplies the previous state. Copy
        # snapshot fields while starting a fresh write log for this invocation.
        options: dict[str, Any] = {
            key.removeprefix("_"): value for key, value in fields.items()
        }
        if _state is None:
            state = _EventState(*snapshot, **options)
        else:
            state = replace(_state, **options)
        object.__setattr__(self, "umo", umo)
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "platform", platform)
        object.__setattr__(self, "command", command)
        object.__setattr__(self, "is_wake", is_wake)
        object.__setattr__(self, "_state", state)

    # Older Hosts read these attributes directly. Keep them available at
    # runtime without advertising them as members of the plugin API.
    if not TYPE_CHECKING:

        @property
        def _source_token(self) -> str | None:
            return self._state.source_token

        @property
        def _extra(self) -> dict[str, JSONValue]:
            return self._state.extra

        @property
        def _message_str(self) -> str | None:
            return self._state.message_str

        @property
        def _extra_writes(self) -> dict[str, JSONValue]:
            return self._state.extra_writes
