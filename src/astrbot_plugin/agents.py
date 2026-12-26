"""Create independent Agents or run the configured Agent for a conversation."""

from __future__ import annotations

from collections.abc import AsyncIterator, Generator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from .assets import AssetRef
from .errors import InvalidRequest
from .events import UMO, MessageEvent
from .message_components import File, Image, Plain, Record, Video
from .messages import MessageChain
from .protocol_registry import JSONValue, register_protocol_dataclass
from .tools import Tool, ToolHandler

if TYPE_CHECKING:
    from .context import PluginContext


class SessionState(StrEnum):
    IDLE = "idle"
    QUEUED = "queued"
    RUNNING = "running"
    CLOSED = "closed"


@register_protocol_dataclass
@dataclass(frozen=True, slots=True)
class PlainInput:
    text: str


@register_protocol_dataclass
@dataclass(frozen=True, slots=True)
class ImageInput:
    source: AssetRef | str
    text: str | None = None


@register_protocol_dataclass
@dataclass(frozen=True, slots=True)
class FileInput:
    source: AssetRef | str
    text: str | None = None


type InputComponent = PlainInput | ImageInput | FileInput


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class PlainOutput:
    type: ClassVar[str] = "plain"
    text: str


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ReasoningOutput:
    type: ClassVar[str] = "reasoning"
    text: str | None = None
    redacted: bool = False


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ImageOutput:
    type: ClassVar[str] = "image"
    source: AssetRef | str | None


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class FileOutput:
    type: ClassVar[str] = "file"
    source: AssetRef | str | None
    name: str | None = None


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class AudioOutput:
    type: ClassVar[str] = "audio"
    source: AssetRef | str | None


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class VideoOutput:
    type: ClassVar[str] = "video"
    source: AssetRef | str | None


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ExtensionOutput:
    type: ClassVar[str] = "extension"
    namespace: str
    name: str
    value: JSONValue


type OutputComponent = (
    PlainOutput
    | ReasoningOutput
    | ImageOutput
    | FileOutput
    | AudioOutput
    | VideoOutput
    | ExtensionOutput
)


class TurnStatus(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class AgentSessionRef:
    """Persistent address of an agent, independent of UMO selection."""

    runtime: str
    session_id: str


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeErrorInfo:
    """Stable error classification and text, without exception objects."""

    code: str
    message: str


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeTokenUsage:
    """Reported token counts; missing values remain distinct from zero."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ContextUsage:
    """Current context occupancy, independent from cumulative billing."""

    tokens: int | None = None
    limit: int | None = None


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class TurnUsage:
    """An authoritative cumulative snapshot for one turn."""

    tokens: RuntimeTokenUsage = field(default_factory=RuntimeTokenUsage)
    source: Literal["requests", "turn", "unknown"] = "unknown"
    complete: bool = False
    context: ContextUsage = field(default_factory=ContextUsage)


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutionMetrics:
    """Runtime-observed durations and actual model/tool step count."""

    duration_ms: float | None = None
    first_token_ms: float | None = None
    steps: int | None = None


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class TurnResult:
    """Settled final reply after hooks and runtime history handling."""

    status: TurnStatus = TurnStatus.COMPLETED
    content: tuple[OutputComponent, ...] = ()
    error: RuntimeErrorInfo | None = None
    reason: str = "completed"
    usage: TurnUsage = field(default_factory=TurnUsage)
    metrics: ExecutionMetrics = field(default_factory=ExecutionMetrics)

    @property
    def text(self) -> str:
        """Extract final plain text without reasoning or intermediate output."""
        return "".join(
            part.text for part in self.content if isinstance(part, PlainOutput)
        )


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class TurnStarted:
    """Execution acquired its serial slot."""

    type: ClassVar[str] = "turn.started"


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class TurnPrepared:
    """Presentation metadata without the model system prompt."""

    type: ClassVar[str] = "turn.prepared"
    user_prompt: str
    model: str
    provider_id: str | None = None
    persona_id: str | None = None
    tool_names: tuple[str, ...] = ()
    streaming: bool = False


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class TextDelta:
    """Append text to one content position in an assistant message."""

    type: ClassVar[str] = "text.delta"
    message_id: str
    part_index: int
    text: str


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ReasoningDelta:
    """Append readable reasoning to one message content position."""

    type: ClassVar[str] = "reasoning.delta"
    message_id: str
    part_index: int
    text: str


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class MessageCompleted:
    """An authoritative full message snapshot replacing earlier deltas."""

    type: ClassVar[str] = "message.completed"
    message_id: str
    content: tuple[OutputComponent, ...]
    status: TurnStatus = TurnStatus.COMPLETED


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class OutputReady:
    """A prepared user-facing output, independent of platform delivery success."""

    type: ClassVar[str] = "output.ready"
    target_umo: UMO
    source: Literal["tool", "reply"]
    content: tuple[OutputComponent, ...]


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class RequestStarted:
    """One provider method invocation, not a hidden HTTP attempt."""

    type: ClassVar[str] = "request.started"
    request_id: str
    provider_id: str | None = None
    model: str
    streaming: bool
    scope: Literal["provider_call"] = "provider_call"


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class RequestFinished:
    """The observed outcome and usage of one provider invocation."""

    type: ClassVar[str] = "request.finished"
    request_id: str
    status: TurnStatus
    usage: RuntimeTokenUsage | None = None
    error: RuntimeErrorInfo | None = None
    duration_ms: float


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ToolStarted:
    """Actual executor entry after validation and plugin hooks."""

    type: ClassVar[str] = "tool.started"
    execution_id: str
    call_id: str
    name: str
    arguments: dict[str, JSONValue]


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ToolProgress:
    """Append or replace an executor output preview."""

    type: ClassVar[str] = "tool.progress"
    execution_id: str
    mode: Literal["append", "replace"]
    content: tuple[OutputComponent, ...]


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ToolFinished:
    """Observed executor settlement, without claims about descendants."""

    type: ClassVar[str] = "tool.finished"
    execution_id: str
    call_id: str
    status: TurnStatus
    content: tuple[OutputComponent, ...] = ()
    structured_result: JSONValue = None
    error: RuntimeErrorInfo | None = None
    exit_code: int | None = None


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class ToolRejected:
    """A tool call rejected before executor entry."""

    type: ClassVar[str] = "tool.rejected"
    call_id: str
    name: str
    arguments: dict[str, JSONValue]
    error: RuntimeErrorInfo
    content: tuple[OutputComponent, ...]


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class UsageUpdated:
    """Replace the turn usage and execution metric snapshots."""

    type: ClassVar[str] = "usage.updated"
    usage: TurnUsage
    metrics: ExecutionMetrics


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class TurnFinished:
    """Terminal result after runtime hooks and history handling."""

    type: ClassVar[str] = "turn.finished"
    result: TurnResult


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeEvent:
    """One attributed fact; database sequence numbers belong to storage."""

    event_id: str
    session: AgentSessionRef
    turn_id: str | None
    created_at: datetime
    payload: RuntimeEventPayload

    @property
    def type(self) -> str:
        return self.payload.type


type RuntimeEventPayload = (
    TurnStarted
    | TurnPrepared
    | TextDelta
    | ReasoningDelta
    | MessageCompleted
    | OutputReady
    | RequestStarted
    | RequestFinished
    | ToolStarted
    | ToolProgress
    | ToolFinished
    | ToolRejected
    | UsageUpdated
    | TurnFinished
)


@register_protocol_dataclass
@dataclass(frozen=True, slots=True, kw_only=True)
class AgentSessionStatus:
    ref: AgentSessionRef
    state: SessionState
    pending_turn_count: int
    active_turn_id: str | None

    @property
    def id(self) -> str:
        return self.ref.session_id


def chain_from_content(content: Sequence[OutputComponent]) -> MessageChain:
    """Convert deliverable Agent output to an SDK message chain."""
    parts = []
    for part in content:
        if isinstance(part, PlainOutput):
            parts.append(Plain(part.text))
        elif isinstance(part, ImageOutput) and part.source is not None:
            parts.append(Image(part.source))
        elif isinstance(part, AudioOutput) and part.source is not None:
            parts.append(Record(part.source))
        elif isinstance(part, VideoOutput) and part.source is not None:
            parts.append(Video(part.source))
        elif isinstance(part, FileOutput) and part.source is not None:
            parts.append(File(part.source, filename=part.name))
    return MessageChain(*parts)


class InputReceipt:
    """Await the Host's confirmation that steering was consumed and saved."""

    def __init__(self, run: AgentRun, receipt_id: str) -> None:
        self._run = run
        self._id = receipt_id

    def __await__(self) -> Generator[Any, None, bool]:
        return self._run._call("receipt", receipt_id=self._id).__await__()


class AgentRun:
    """A handle to one Host-owned turn, valid for this Runner connection."""

    def __init__(self, ctx: PluginContext, run_id: str) -> None:
        self._ctx = ctx
        self.id = run_id

    async def _call(self, operation: str, **payload: Any) -> Any:
        return await self._ctx._invoke_capability(
            "agent.run", operation, {"run_id": self.id, **payload}
        )

    async def result(self) -> TurnResult:
        return await self._call("result")

    def events(self) -> AsyncIterator[RuntimeEvent]:
        """Replay execution events, then follow the turn until it finishes."""
        return self._ctx._invoke_capability_stream(
            "agent.run", "events", {"run_id": self.id}
        )

    async def get_session(self) -> AgentSessionStatus:
        """Return the current state of the turn's runtime session."""
        return await self._call("session")

    session = get_session

    async def cancel(self) -> None:
        await self._call("cancel")

    async def follow_up(
        self,
        *,
        input_message: Sequence[InputComponent],
        send_to_user: bool | None = None,
    ) -> AgentRun:
        """Queue another turn in the same runtime and conversation."""
        run_id = await self._call(
            "follow_up", input_message=tuple(input_message), send_to_user=send_to_user
        )
        return AgentRun(self._ctx, run_id)

    async def steer(
        self, *, input_message: Sequence[InputComponent]
    ) -> InputReceipt | None:
        receipt_id = await self._call("steer", input_message=tuple(input_message))
        return InputReceipt(self, receipt_id) if receipt_id is not None else None


@dataclass(slots=True, eq=False, repr=False)
class Agent:
    """An independent Agent owned by the current Runner connection.

    The Host maintains the conversation across turns. Only persistent Agents
    have a conversation_id. Close the handle when done to release its tools.
    """

    _ctx: PluginContext
    _agent_id: str | None
    conversation_id: str | None
    _handler_ids: tuple[str, ...]

    async def run_turn(self, *, input_message: Sequence[InputComponent]) -> AgentRun:
        """Queue a turn without sending the output to a chat.

        Args:
            input_message: Text, image and file components for this turn.

        Returns:
            A handle for observing or cancelling this turn.
        """
        if self._agent_id is None:
            raise InvalidRequest("Agent is closed")
        run_id = await self._ctx._invoke_capability(
            "agent.run",
            "run_created_turn",
            {"agent_id": self._agent_id, "input_message": tuple(input_message)},
        )
        return AgentRun(self._ctx, run_id)

    async def close(self) -> None:
        """Release this Agent and its callbacks, preserving any saved history."""
        if self._agent_id is None:
            return
        agent_id, self._agent_id = self._agent_id, None
        try:
            await self._ctx._invoke_capability(
                "agent.run", "close", {"agent_id": agent_id}
            )
        finally:
            for handler_id in self._handler_ids:
                self._ctx._unregister_dynamic_tool(handler_id)

    async def __aenter__(self) -> Agent:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()


class AgentService:
    def __init__(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    async def create(
        self,
        *,
        provider_id: str | None = None,
        system_prompt: str = "",
        tools: Sequence[str | ToolHandler | Tool] = (),
        persistent: bool = False,
        max_steps: int = 30,
    ) -> Agent:
        """Create an independent Agent with an initially empty conversation.

        Args:
            provider_id: Chat provider ID. Defaults to the Host's selection.
            system_prompt: Instructions for this Agent across turns.
            tools: Names of this plugin's registered tools or private async
                functions and Tool instances. No tools are inherited.
            persistent: Save the conversation on the Host if true.
            max_steps: Maximum number of model steps per turn.

        Returns:
            An Agent handle. Use it with async with or await close() when done.

        Raises:
            CapabilityDenied: The plugin lacks agent.run.
            InvalidRequest: An option or tool selection is invalid.
            InvalidPluginDefinition: A private tool handler is invalid.
        """
        if provider_id is not None and (
            not isinstance(provider_id, str) or not provider_id.strip()
        ):
            raise InvalidRequest("provider_id must be a nonempty string")
        if not isinstance(system_prompt, str):
            raise InvalidRequest("system_prompt must be a string")
        if type(persistent) is not bool:
            raise InvalidRequest("persistent must be a boolean")
        if type(max_steps) is not int or max_steps < 1:
            raise InvalidRequest("max_steps must be a positive integer")
        if isinstance(tools, (str, bytes)) or not isinstance(tools, Sequence):
            raise InvalidRequest("tools must be a sequence of names or handlers")

        selected: list[str | dict[str, Any]] = []
        names: set[str] = set()
        handler_ids: list[str] = []
        try:
            for tool in tools:
                if isinstance(tool, str):
                    name = tool
                    selected.append(name)
                else:
                    definition, handler_id = self._ctx.tools._bind(tool, prefix="agent")
                    handler_ids.append(handler_id)
                    name = definition.name
                    selected.append(
                        {"definition": definition, "handler_id": handler_id}
                    )
                if not name.strip() or name in names:
                    raise InvalidRequest("tool names must be nonempty and unique")
                names.add(name)
            result = await self._ctx._invoke_capability(
                "agent.run",
                "create",
                {
                    "provider_id": provider_id,
                    "system_prompt": system_prompt,
                    "tools": selected,
                    "persistent": persistent,
                    "max_steps": max_steps,
                    "umo": self._ctx._ambient_umo(),
                },
            )
            return Agent(
                self._ctx,
                result["agent_id"],
                result["conversation_id"],
                tuple(handler_ids),
            )
        except BaseException:
            for handler_id in handler_ids:
                self._ctx._unregister_dynamic_tool(handler_id)
            raise

    async def run_turn(
        self,
        *,
        input_message: Sequence[InputComponent],
        umo: UMO | None = None,
        send_to_user: bool = True,
        source_event: MessageEvent | None = None,
        conversation_id: str | None = None,
        metadata: dict[str, JSONValue] | None = None,
    ) -> AgentRun:
        """Submit a turn to a conversation using its configured Agent.

        Pass conversation_id to target an existing conversation.
        Omit the UMO to use the source event or the current message. Without
        a message, the Host can use a Core conversation ID to infer the UMO.
        An explicit source event must come from an active Host invocation.
        """
        target = umo
        if target is None:
            target = (
                source_event.umo
                if source_event is not None
                else self._ctx._ambient_umo()
            )
        if target is None and conversation_id is None:
            raise InvalidRequest(
                "agent.run requires a UMO, source event, or conversation ID"
            )
        if source_event is not None:
            if not source_event._source_token:
                raise InvalidRequest("source event must come from the Host")
            if source_event.umo != target:
                raise InvalidRequest("source event belongs to another UMO")
            source_id = source_event._source_token
        else:
            event = self._ctx._ambient_event()
            source_id = (
                event._source_token
                if event is not None and event.umo == target
                else None
            )
        run_id = await self._ctx._invoke_capability(
            "agent.run",
            "run_turn_from_event" if source_event is not None else "run_turn",
            {
                "umo": target,
                "input_message": tuple(input_message),
                "send_to_user": send_to_user,
                "session_id": conversation_id,
                "metadata": metadata,
                "source_event_id": source_id,
            },
        )
        return AgentRun(self._ctx, run_id)
