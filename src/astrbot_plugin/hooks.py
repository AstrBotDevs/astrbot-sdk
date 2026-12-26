from __future__ import annotations

from collections.abc import AsyncGenerator, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, SupportsIndex

from ._llm_request import _freeze, _LLMRequestImpl
from .context import PluginContext
from .conversations import ContentPart, Message
from .llm import ChatResponse
from .message_components import MessageSegment
from .messages import MessageChain
from .protocol.codec import decode_value, encode_message_chain, encode_value
from .protocol_registry import JSONValue, register_protocol_dataclass
from .registration import hooks as _decorators

llm_request: Final = _decorators.llm_request
llm_chunk: Final = _decorators.llm_chunk
llm_response: Final = _decorators.llm_response
before_tool_call: Final = _decorators.before_tool_call
after_tool_call: Final = _decorators.after_tool_call
before_message_send: Final = _decorators.before_message_send
after_message_send: Final = _decorators.after_message_send
agent_start: Final = _decorators.agent_start
agent_end: Final = _decorators.agent_end
waiting_llm_request: Final = _decorators.waiting_llm_request
plugin_error: Final = _decorators.plugin_error
plugin_loaded: Final = _decorators.plugin_loaded
plugin_unloaded: Final = _decorators.plugin_unloaded


class LLMRequest:
    """Current model request passed to a ``hooks.llm_request`` handler.

    Properties are read-only. Edits require ``llm.modify`` and are visible
    immediately. The Host applies them when the handler returns successfully.
    Unauthorized edits raise ``CapabilityDenied``. After the hook ends, edits
    and lazy reads of the system prompt or history raise ``InvalidRequest``.
    """

    __slots__ = ("_impl",)

    def __init__(self, context: PluginContext[Any], payload: Mapping[str, Any]) -> None:
        self._impl = _LLMRequestImpl(context, payload)

    @property
    def input(self) -> Message:
        """Current user message with text and lazy media references."""
        return self._impl.input

    @property
    def model(self) -> str | None:
        """Model override, or None to use the provider default."""
        return self._impl.model

    @property
    def provider_id(self) -> str | None:
        """Selected provider, if known to the Host."""
        return self._impl.provider_id

    @property
    def context_count(self) -> int:
        """History length including pending appends, excluding the current input."""
        return self._impl.context_count

    async def get_system_prompt(self) -> str:
        """Read the system prompt, including this hook's pending section edits.

        The first call fetches the prompt. Later calls reuse it within the hook.
        """
        return await self._impl.get_system_prompt()

    async def get_contexts(self, *, limit: int, offset: int = 0) -> tuple[Message, ...]:
        """Read up to ``limit`` recent messages, oldest first.

        The offset skips the newest messages. A nonpositive limit or negative
        offset raises ValueError.
        """
        return await self._impl.get_contexts(limit=limit, offset=offset)

    def iter_contexts(self) -> AsyncGenerator[Message, None]:
        """Stream history oldest first without retaining earlier batches."""
        return self._impl.iter_contexts()

    def set_model(self, model: str | None) -> None:
        """Override the model, or reset it with None."""
        self._impl.set_model(model)

    def set_provider(self, provider_id: str, *, model: str | None = None) -> None:
        """Select a provider, resetting any previous model override by default."""
        self._impl.set_provider(provider_id, model=model)

    def set_prompt(self, prompt: str) -> None:
        """Replace only the prompt, keeping extra user content and attachments."""
        self._impl.set_prompt(prompt)

    def append_user_content(self, content: str | ContentPart) -> None:
        """Append text or an asset to the user message before its attachments."""
        self._impl.append_user_content(content)

    def append_context(self, message: Message) -> None:
        """Append a user or assistant history message without tool calls."""
        self._impl.append_context(message)

    def set_system_section(self, name: str, text: str) -> None:
        """Add or update this plugin's named instruction for the current request.

        Use 1–64 ASCII letters, digits, underscores or hyphens for the name.
        Text must be nonblank and at most 64 KiB in UTF-8. Each hook allows
        up to 128 section edits including removals.
        """
        self._impl.set_system_section(name, text)

    def remove_system_section(self, name: str) -> None:
        """Remove this plugin's named instruction if it exists on this request."""
        self._impl.remove_system_section(name)

    async def _close(self) -> None:
        await self._impl.close()

    def _write_ops(self) -> list[dict[str, Any]]:
        return self._impl.ops


class HookWriteError(AttributeError):
    """Raised when a hook writes an undeclared DTO field."""


def _encode_item(value: Any) -> JSONValue:
    """Encode one tracked value; message segments use the chain codec."""
    if isinstance(value, MessageSegment):
        # Hook chains are pass-through state; inbound unknown segments must
        # round-trip through write ops unchanged.
        return encode_message_chain(MessageChain(value), allow_unknown=True)[0]
    return encode_value(value)


class TrackedList[T](list[T]):
    """List that records mutation operations for Host-side application."""

    def __init__(
        self, field: str, values: Iterable[T] | None, ops: list[dict[str, Any]]
    ) -> None:
        super().__init__(values or [])
        self._field = field
        self._ops = ops

    def append(self, value: T) -> None:
        super().append(value)
        self._ops.append(
            {"field": self._field, "op": "append", "value": _encode_item(value)},
        )

    def extend(self, values: Iterable[T]) -> None:
        values = list(values)
        super().extend(values)
        self._ops.append(
            {
                "field": self._field,
                "op": "extend",
                "value": [_encode_item(item) for item in values],
            },
        )

    def clear(self) -> None:
        super().clear()
        self._ops.append({"field": self._field, "op": "clear"})

    def _replace(self, values: Iterable[T]) -> None:
        super().clear()
        super().extend(values)
        self._ops.append(
            {
                "field": self._field,
                "op": "set",
                "value": [_encode_item(item) for item in self],
            },
        )

    def __setitem__(self, index: Any, value: Any) -> None:
        super().__setitem__(index, value)
        self._replace(list(self))

    def __delitem__(self, index: Any) -> None:
        super().__delitem__(index)
        self._replace(list(self))

    def insert(self, index: SupportsIndex, value: T) -> None:
        super().insert(index, value)
        self._replace(list(self))

    def pop(self, index: SupportsIndex = -1) -> T:
        value = super().pop(index)
        self._replace(list(self))
        return value

    def remove(self, value: T) -> None:
        super().remove(value)
        self._replace(list(self))


class HookDTO:
    """Mutable hook-stage DTO recording field writes.

    Plugins mutate fields directly.
    The Runner forwards recorded operations to the Host after the handler
    returns. Undeclared fields fail fast with AttributeError.
    """

    _fields: ClassVar[frozenset[str]]
    _list_fields: ClassVar[frozenset[str]] = frozenset()
    _ops: list[dict[str, Any]]
    _values: dict[str, Any]

    def __init__(self, **values: Any) -> None:
        object.__setattr__(self, "_ops", [])
        object.__setattr__(self, "_values", dict(values))

    def _read_field(self, name: str) -> Any:
        try:
            return object.__getattribute__(self, "_values")[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def _write_field(self, name: str, value: Any) -> None:
        if name not in self._fields:
            raise HookWriteError(
                f"{type(self).__name__} has no writable field {name!r}"
            )
        encoded: JSONValue
        if name in self._list_fields:
            if not isinstance(value, TrackedList):
                value = TrackedList(name, value, self._ops)
            # List fields may hold message segments, which only the chain
            # codec can encode.
            encoded = [_encode_item(item) for item in value]
        else:
            encoded = encode_value(value)
        self._values[name] = value
        self._ops.append({"field": name, "op": "set", "value": encoded})

    # Only declared fields exist for callers. A static __getattr__ or __setattr__
    # accepting any name would silently accept typos in plugin code.
    if not TYPE_CHECKING:
        __getattr__ = _read_field
        __setattr__ = _write_field

    def _init_lists(self) -> None:
        for name in self._list_fields:
            self._values[name] = TrackedList(name, self._values.get(name), self._ops)

    def _write_ops(self) -> list[dict[str, Any]]:
        return self._ops


class LLMResponse(HookDTO):
    """Mutable view of an LLM response for hooks."""

    content: str | None
    reasoning_content: str | None

    _fields = frozenset({"content", "reasoning_content"})


@dataclass(frozen=True, slots=True)
class ToolCall:
    """Read-only snapshot of a pending tool call, including nested arguments."""

    name: str
    description: str
    args: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(self, "args", _freeze(self.args))


class ToolResult(HookDTO):
    """Mutable view of a completed tool call for hooks."""

    content: str

    if TYPE_CHECKING:
        # HookDTO supplies these fields from the snapshot and rejects writes.
        @property
        def name(self) -> str: ...

        @property
        def description(self) -> str: ...

        @property
        def args(self) -> Mapping[str, Any]: ...

    _fields = frozenset({"content"})


class MessageResult(HookDTO):
    """Mutable view of an outbound message result for hooks."""

    if TYPE_CHECKING:
        # Assignment accepts a whole chain or any iterable of segments.
        @property
        def chain(self) -> list[MessageSegment]: ...

        @chain.setter
        def chain(self, value: Iterable[MessageSegment]) -> None: ...

    _fields = frozenset({"chain"})
    _list_fields = frozenset({"chain"})


@register_protocol_dataclass
@dataclass(frozen=True, slots=True)
class PluginError:
    """Details of a plugin handler failure (observe-only hook payload)."""

    plugin_name: str
    handler_name: str
    error: str
    traceback: str


@dataclass(frozen=True, slots=True)
class AgentEnd:
    """Observe why the Agent ended, with an optional final model response."""

    run_end_reason: str | None
    run_error: str | None
    response: ChatResponse | None


def build_stage_dto(
    stage: str, payload: Any, *, context: PluginContext[Any] | None = None
) -> Any:
    """Build the stage DTO for one hook stage from its snapshot payload.

    Request hooks bind lazy reads to their plugin context. Other stages use
    tracked or frozen DTOs.
    """
    payload = dict(payload or {})
    if stage == "llm_request":
        if context is None:
            raise ValueError("llm_request requires a plugin context")
        return LLMRequest(context, payload)
    if stage == "llm_response":
        dto: HookDTO = LLMResponse(**payload)
    elif stage == "tool_call":
        return ToolCall(**payload)
    elif stage == "tool_result":
        dto = ToolResult(**payload)
    elif stage == "message_result":
        dto = MessageResult(**payload)
    elif stage == "agent_end":
        return AgentEnd(
            payload.get("run_end_reason"),
            payload.get("run_error"),
            payload.get("response"),
        )
    elif stage == "plugin_error":
        return PluginError(**payload)
    elif stage in {"plugin_loaded", "plugin_unloaded"}:
        return decode_value({"$type": "PluginInfo", "value": payload})
    else:
        return None
    dto._init_lists()
    return dto
