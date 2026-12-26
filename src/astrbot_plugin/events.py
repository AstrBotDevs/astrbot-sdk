from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, overload

from ._event import _EventCompatibility
from .chatui import ViewResult
from .message_components import ButtonInteraction, Image, MediaSource, UIInteraction
from .messages import MessageChain, MessageLike, to_message_chain
from .protocol_registry import JSONValue
from .results import EventResult, MessageResult, Propagation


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


@dataclass(frozen=True, slots=True, init=False)
class MessageEvent(_EventCompatibility):
    """One incoming message with its routing and invocation context."""

    umo: UMO
    message: IncomingMessage
    platform: PlatformInfo
    command: CommandInvocation | None = None
    is_wake: bool = False

    @overload
    def get_extra(
        self, key: None = None, default: object = None
    ) -> dict[str, JSONValue]: ...

    @overload
    def get_extra(self, key: str) -> JSONValue: ...

    @overload
    def get_extra[T](self, key: str, default: T) -> JSONValue | T: ...

    def get_extra(self, key: str | None = None, default: Any = None) -> Any:
        """Read a public extra from this invocation's local event snapshot."""
        return self._state.get_extra(key, default)

    def set_extra(self, key: str, value: JSONValue) -> None:
        """Queue a public extra to write back after the invocation succeeds."""
        self._state.set_extra(key, value)

    def get_message_str(self) -> str:
        """Return Core's processed text, with the raw chain as a local fallback."""
        return self._state.get_message_str(self.message)

    def chain_result(
        self,
        content: MessageLike,
        *,
        quote: bool = False,
        propagation: Propagation = Propagation.CONTINUE,
    ) -> MessageResult:
        """Build a result to return or yield through the message pipeline.

        Args:
            content: Text, a segment, a sequence of segments or a message chain.
            quote: Request a reference to the incoming message.
            propagation: Whether to continue processing after this result.

        Returns:
            A message result without any immediate send.
        """
        return MessageResult(
            message=to_message_chain(content), quote=quote, propagation=propagation
        )

    def plain_result(
        self,
        text: str,
        *,
        quote: bool = False,
        propagation: Propagation = Propagation.CONTINUE,
    ) -> MessageResult:
        """Build a plain text result for the message pipeline."""
        return self.chain_result(text, quote=quote, propagation=propagation)

    def image_result(
        self,
        url_or_path: MediaSource,
        *,
        quote: bool = False,
        propagation: Propagation = Propagation.CONTINUE,
    ) -> MessageResult:
        """Build an image result from an HTTP(S) URL, file, bytes or asset."""
        if isinstance(url_or_path, str) and not url_or_path.startswith(
            ("https://", "http://")
        ):
            image = Image.from_file(url_or_path)
        else:
            image = Image(url_or_path)
        return self.chain_result(image, quote=quote, propagation=propagation)

    async def reply(self, content: MessageLike, *, quote: bool = False) -> None:
        """Send immediately through the active platform event.

        Args:
            content: Text, segments or a message chain to send.
            quote: Request a reference to the incoming message.

        Raises:
            InvalidRequest: This event is not active or its reference expired.
            CapabilityDenied: The plugin lacks the message.send grant.
        """
        await self._state.reply(self, content, quote=quote)

    def get_button_interaction(self) -> ButtonInteraction | None:
        """Return the first button interaction in this message, if present."""
        return next(
            (
                part
                for part in self.message.chain
                if isinstance(part, ButtonInteraction)
            ),
            None,
        )

    def get_ui_interaction(self) -> UIInteraction | None:
        """Return the first UI interaction in this message, if present."""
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
        if name is None and self.get_ui_interaction() is None:
            raise ValueError("updating a view requires a UI interaction")
        return ViewResult(data=data, name=name, text=text, title=title)

    def stop(self) -> EventResult:
        """Stop propagation to subsequent message handlers."""
        return EventResult(propagation=Propagation.STOP)
