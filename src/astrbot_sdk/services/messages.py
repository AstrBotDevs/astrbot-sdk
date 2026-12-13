from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from ..errors import InvalidRequest
from ..events import UMO
from ..messages import MessageChain, MessageLike, to_message_chain
from .assets import prepare_outbound_chain

if TYPE_CHECKING:
    from ..context import PluginContext

_MESSAGE_SEND_CAPABILITY = "message.send"


@dataclass(frozen=True, slots=True)
class SendReceipt:
    """Acknowledge one proactively sent message."""

    message_id: str


class MessageService:
    """Send messages outside the current event Pipeline."""

    def __init__(self, ctx: PluginContext) -> None:
        """Initialize the message service.

        Args:
            ctx: Owning plugin context used for Host invocation.
        """
        self._ctx = ctx
        self._outbound: dict[str, AsyncIterator[MessageChain]] = {}

    async def send_streaming(
        self, stream: AsyncIterator[MessageLike], *, use_fallback: bool = False
    ) -> None:
        """Stream a reply to the current event through its platform adapter.

        Args:
            stream: Outgoing chunks consumed on demand.
            use_fallback: Allow the adapter's segmented delivery fallback.
        """
        event = self._ctx._ambient_event()
        if event is None or event._source_token is None:
            raise InvalidRequest(
                "Streaming requires an active message event with message.send"
            )

        async def chunks() -> AsyncIterator[MessageChain]:
            self._ctx._bind_ambient_event(event)
            self._ctx._bind_ambient_umo(event.umo)
            try:
                async for item in stream:
                    yield to_message_chain(item)
            finally:
                if hasattr(stream, "aclose"):
                    await stream.aclose()

        token = uuid4().hex
        self._outbound[token] = chunks()
        try:
            await self._ctx._invoke_capability(
                _MESSAGE_SEND_CAPABILITY,
                "send_streaming",
                {
                    "source_token": event._source_token,
                    "token": token,
                    "use_fallback": use_fallback,
                },
            )
        finally:
            self._outbound.pop(token, None)

    async def send(self, umo: UMO, content: MessageLike) -> SendReceipt:
        """Send a message to an arbitrary session.

        Args:
            umo: Target session. The Host validates capability and scope.
            content: Message content converted to a MessageChain.

        Returns:
            Receipt of the sent message.

        Raises:
            CapabilityDenied: ``message.send`` was not granted.
        """
        chain = await prepare_outbound_chain(
            to_message_chain(content),
            self._ctx.assets,
        )
        result = await self._ctx._invoke_capability(
            _MESSAGE_SEND_CAPABILITY,
            "send",
            {"umo": umo, "message": chain},
        )
        message_id = result.get("message_id", "")
        return SendReceipt(message_id=str(message_id))
