from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .message_components import ButtonInteraction, UIInteraction
from .messages import MessageChain, MessageLike, to_message_chain
from .protocol_registry import JSONValue
from .results import EventResult, MessageResult, Propagation

if TYPE_CHECKING:
    from .chatui import ViewResult


class MessageType(StrEnum):
    PRIVATE = "private"
    GROUP = "group"
    OTHER = "other"


class SenderRole(StrEnum):
    MEMBER = "member"
    ADMIN = "admin"


@dataclass(frozen=True, slots=True)
class UMO:
    platform_id: str
    message_type: MessageType
    session_id: str

    def __str__(self) -> str:
        message_type = {
            MessageType.PRIVATE: "FriendMessage",
            MessageType.GROUP: "GroupMessage",
            MessageType.OTHER: "OtherMessage",
        }[self.message_type]
        return f"{self.platform_id}:{message_type}:{self.session_id}"


@dataclass(frozen=True, slots=True)
class Sender:
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    """Message snapshot, including the sender's effective role for this event."""

    id: str
    chain: MessageChain
    sender: Sender
    timestamp: datetime
    type: MessageType
    role: SenderRole = SenderRole.MEMBER


@dataclass(frozen=True, slots=True)
class PlatformInfo:
    """Platform instance ID and adapter type, without access to the client."""

    id: str
    type: str


@dataclass(frozen=True, slots=True)
class CommandInvocation:
    path: str
    arguments: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "arguments",
            MappingProxyType(dict(self.arguments)),
        )


@dataclass(frozen=True, slots=True)
class MessageEvent:
    """One incoming message with its routing and invocation context."""

    umo: UMO
    message: IncomingMessage
    platform: PlatformInfo
    command: CommandInvocation | None = None
    is_wake: bool = False
    _source_token: str | None = field(default=None, repr=False, compare=False)
    _extra: dict[str, JSONValue] = field(default_factory=dict, repr=False)
    _message_str: str | None = field(default=None, repr=False)
    _extra_writes: dict[str, JSONValue] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def get_extra(self, key: str | None = None, default: Any = None) -> Any:
        """Read a public extra from this invocation's local event snapshot."""
        if key is None:
            return deepcopy({**self._extra, **self._extra_writes})
        if key in self._extra_writes:
            return deepcopy(self._extra_writes[key])
        if key in self._extra:
            return deepcopy(self._extra[key])
        return default

    def set_extra(self, key: str, value: JSONValue) -> None:
        """Queue a public extra to write back after the invocation succeeds."""
        if not isinstance(key, str):
            raise TypeError("event extra keys must be strings")
        try:
            self._extra_writes[key] = json.loads(json.dumps(value, allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise ValueError("event extra values must be JSON serializable") from exc

    def get_message_str(self) -> str:
        """Return Core's processed text, with the raw chain as a local fallback."""
        return (
            self.message.chain.text if self._message_str is None else self._message_str
        )

    def reply(
        self,
        content: MessageLike,
        *,
        quote: bool = False,
        propagation: Propagation = Propagation.CONTINUE,
    ) -> MessageResult:
        """Build a reply for the current message pipeline."""
        return MessageResult(
            message=to_message_chain(content), quote=quote, propagation=propagation
        )

    def get_button_interaction(self) -> ButtonInteraction | None:
        return next(
            (
                part
                for part in self.message.chain
                if isinstance(part, ButtonInteraction)
            ),
            None,
        )

    def get_ui_interaction(self) -> UIInteraction | None:
        return next(
            (part for part in self.message.chain if isinstance(part, UIInteraction)),
            None,
        )

    def view_result(
        self,
        *,
        data: dict[str, JSONValue],
        name: str | None = None,
        text: str = "",
        title: str = "",
    ) -> ViewResult:
        """Create a named card or replace the card initiating this action."""
        from .chatui import ViewResult

        if name is None and self.get_ui_interaction() is None:
            raise ValueError("updating a view requires a UI interaction")
        return ViewResult(data=data, name=name, text=text, title=title)

    def stop(self) -> EventResult:
        return EventResult(propagation=Propagation.STOP)
