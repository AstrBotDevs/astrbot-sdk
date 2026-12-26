"""Public service interfaces available on PluginContext.

Use these protocols to annotate plugin helpers and their test doubles.
The SDK supplies the concrete services when it creates a context.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, overload

from .. import context
from ..agents import AgentRun, InputComponent
from ..assets import AssetRef
from ..conversations import Conversation, ConversationRevision, Message
from ..decision import (
    DecisionAnswer,
    DecisionChoiceAnswer,
    DecisionQuestion,
    DecisionState,
)
from ..events import UMO, MessageEvent
from ..llm import (
    AgentRequest,
    AgentResponse,
    Batching,
    ChatChunk,
    ChatResponse,
    EmbeddingResponse,
    LLMInput,
    ProviderInfo,
    ProviderKind,
    RerankResult,
    Transcript,
)
from ..messages import MessageLike
from ..personas import Persona, Personality
from ..protocol_registry import JSONValue
from ..render import RenderOptions, TextRenderOptions
from ..tools import Tool, ToolDefinition, ToolHandler, ToolRef
from ..web import WebRouteRegistration
from .messages import SendReceipt
from .sessions import SessionFilter, SessionWait

__all__ = [
    "AgentService",
    "AssetService",
    "ConversationService",
    "DecisionService",
    "LLMService",
    "MessageService",
    "PersonaService",
    "PluginRegistryService",
    "PluginServiceRegistry",
    "PluginStorage",
    "RenderService",
    "SessionService",
    "ToolService",
    "WebService",
]


class PluginStorage(Protocol):
    """Access plugin-scoped persistent storage provided by the Host."""

    data_dir: Path

    @overload
    async def get(self, key: str) -> JSONValue:
        """Read a JSON value or return None for a missing key."""
        ...

    @overload
    async def get[T](self, key: str, default: T) -> JSONValue | T:
        """Read a JSON value or return the supplied default for a missing key."""
        ...

    async def set(self, key: str, value: JSONValue) -> None:
        """Write one JSON value into the plugin KV store."""
        ...

    async def delete(self, key: str) -> None:
        """Remove one key from the plugin KV store."""
        ...

    async def has(self, key: str) -> bool:
        """Check whether a key exists without reading its value."""
        ...

    async def clear(self) -> None:
        """Delete this plugin's KV entries across all sessions."""
        ...

    async def keys(self) -> list[str]:
        """Return this plugin's keys in ascending order."""
        ...

    def iter_items(self) -> AsyncIterator[tuple[str, JSONValue]]:
        """Read stored entries lazily in ascending key order."""
        ...

    async def count(self) -> int:
        """Return the number of keys belonging to this plugin."""
        ...


class MessageService(Protocol):
    """Send messages outside the current event Pipeline."""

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
        ...


class AssetService(Protocol):
    """Transfer media blobs between the Runner and the Host asset store."""

    async def upload(
        self,
        source: Path | bytes,
        *,
        filename: str | None = None,
        media_type: str | None = None,
        lifetime: Literal["persistent", "event", "temporary"]
        | timedelta = "persistent",
    ) -> AssetRef:
        """Upload a local blob into the Host asset store.

        A local Host can offer a staging file. Other transfers use inline
        data or bounded RPC chunks.

        Args:
            source: Local file or in-memory bytes.
            filename: Optional display filename.
            media_type: Optional MIME type.
            lifetime: Keep until released, for the current event, for one hour
                ("temporary"), or for a positive duration.

        Returns:
            Reference to the stored asset.

        Raises:
            InvalidRequest: The lifetime is invalid or the event is unavailable.
        """
        ...

    async def release(self, asset: AssetRef) -> None:
        """Release an asset, allowing a pending event reply to finish first."""
        ...

    def temporary(
        self,
        source: Path | bytes,
        *,
        filename: str | None = None,
        media_type: str | None = None,
    ) -> AbstractAsyncContextManager[AssetRef]:
        """Upload an asset for this block and release it on exit."""
        ...

    async def download(self, asset: AssetRef) -> Path:
        """Download an asset into a Runner-local file."""
        ...


class SessionService(Protocol):
    """Linear multi-turn waits on inbound session messages."""

    def wait(
        self,
        event: MessageEvent | None = None,
        *,
        filter: SessionFilter | None = None,
        timeout: float = 60.0,
    ) -> SessionWait:
        """Start a linear multi-turn wait scoped from one event.

        Args:
            event: Initiating event. Defaults to the ambient handler event.
            filter: Session key mapping. Defaults to DefaultSessionFilter.
            timeout: Default per-turn timeout in seconds.

        Returns:
            Async context manager yielding the SessionWait handle.

        Raises:
            InvalidRequest: No event is available or the timeout is invalid.
        """
        ...


class LLMService(Protocol):
    """Call AstrBot chat providers through typed SDK DTOs."""

    async def current_provider(
        self,
        kind: ProviderKind,
        *,
        umo: UMO | None = None,
    ) -> ProviderInfo | None:
        """Return the provider currently selected for the given kind."""
        ...

    async def list_providers(self, kind: ProviderKind) -> list[ProviderInfo]:
        """Return provider metadata for the given kind."""
        ...

    async def generate(
        self,
        input: LLMInput,
        *,
        messages: tuple[Message, ...] = (),
        umo: UMO | None = None,
        chat_provider_id: str | None = None,
        system_prompt: str | None = None,
        tools: tuple[str, ...] | None = None,
    ) -> ChatResponse:
        """Run one chat completion.

        ``input`` is the new user input: a plain string, one Message, or
        a tuple mixing both. ``messages`` carries the prior
        history, with the input appended after it.

        Args:
            input: User input for this turn.
            messages: Prior conversation history.
            umo: Optional session for provider selection.
            chat_provider_id: Optional explicit chat provider instance.
            system_prompt: Optional system prompt override.
            tools: Names of this plugin's active registered tools to offer to the model.

        Returns:
            The completion text and any tool calls requested by the model.
        """
        ...

    async def rerank(
        self,
        query: str,
        documents: list[str] | tuple[str, ...],
        *,
        provider_id: str | None = None,
        top_n: int | None = None,
    ) -> list[RerankResult]:
        """Rank candidate documents, retaining their original indices."""
        ...

    async def embed(
        self,
        input: str | tuple[str, ...],
        *,
        provider_id: str | None = None,
        umo: UMO | None = None,
    ) -> EmbeddingResponse:
        """Embed one or more texts with an embedding provider."""
        ...

    async def transcribe(
        self,
        audio: AssetRef | str,
        *,
        provider_id: str | None = None,
        umo: UMO | None = None,
    ) -> Transcript:
        """Transcribe audio into text with an STT provider."""
        ...

    async def synthesize(
        self,
        text: str,
        *,
        provider_id: str | None = None,
        umo: UMO | None = None,
    ) -> AssetRef:
        """Synthesize speech from text with a TTS provider."""
        ...

    async def run_agent(self, request: AgentRequest) -> AgentResponse:
        """Run the built-in agent with tools registered by this plugin."""
        ...

    def stream(
        self,
        input: LLMInput,
        *,
        messages: tuple[Message, ...] = (),
        umo: UMO | None = None,
        provider_id: str | None = None,
        system_prompt: str | None = None,
        batching: Batching = "moderate",
    ) -> AsyncGenerator[ChatChunk, None]:
        """Stream one chat completion chunk by chunk.

        The Host forwards the first chunk immediately and may combine adjacent
        text or reasoning increments after that. Chunk boundaries can vary.
        After the first chunk, requesting another lets the Host read up to
        seven chunks ahead. Use contextlib.aclosing to close the provider
        stream promptly when breaking out of the loop.

        Args:
            input: Current user input or messages.
            messages: Conversation history preceding the input.
            umo: Session for provider selection.
            provider_id: Explicit chat provider instance.
            system_prompt: Optional system instruction.
            batching: Host batching profile. Light favors latency and heavy
                reduces the number of chunks.

        Returns:
            An asynchronous iterator of ordered output increments.

        Raises:
            InvalidRequest: The input or batching profile is invalid.
        """
        ...


class AgentService(Protocol):
    """Run a turn with the configured agent."""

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
        """Submit a turn to a conversation using its configured agent."""
        ...


class DecisionService(Protocol):
    """Ask the configured model for structured decisions."""

    async def ask(
        self,
        questions: Mapping[str, DecisionQuestion],
        state: DecisionState | None = None,
        *,
        provider_id: str | None = None,
    ) -> Mapping[str, DecisionAnswer]:
        """Ask several questions in one request, preserving their keys."""
        ...

    async def choose(
        self,
        question: str,
        criteria: Mapping[str, str] | Sequence[str],
        *,
        state: DecisionState | None = None,
        provider_id: str | None = None,
    ) -> DecisionChoiceAnswer:
        """Choose one option and return the full probability distribution."""
        ...

    async def yes_no(
        self,
        question: str,
        *,
        state: DecisionState | None = None,
        threshold: float = 0.5,
        provider_id: str | None = None,
        default: bool | None = None,
    ) -> bool:
        """Compare a positive answer's probability with the given threshold."""
        ...


class ToolService(Protocol):
    """Register and remove dynamic LLM tools at runtime."""

    @overload
    async def register(self, tool: Tool | ToolHandler, handler: None = None) -> ToolRef:
        """Register a tool instance or infer a schema from an async handler."""
        ...

    @overload
    async def register(self, tool: ToolDefinition, handler: ToolHandler) -> ToolRef:
        """Register a handler with an explicit tool definition."""
        ...

    async def unregister(self, tool: ToolRef) -> None:
        """Remove one dynamically registered tool."""
        ...


class ConversationService(Protocol):
    """Read and manage conversations through AstrBot's plugin API."""

    async def get_curr_conversation_id(self, unified_msg_origin: str) -> str | None:
        """Return the selected conversation ID for a session."""
        ...

    async def get_conversation(
        self,
        unified_msg_origin: str,
        conversation_id: str,
        create_if_not_exists: bool = False,
    ) -> Conversation | None:
        """Read a conversation, optionally creating one if the ID is missing."""
        ...

    async def get_conversations(
        self,
        unified_msg_origin: str | None = None,
        platform_id: str | None = None,
    ) -> list[Conversation]:
        """List conversations for the specified or current message session."""
        ...

    async def new_conversation(
        self,
        unified_msg_origin: str,
        platform_id: str | None = None,
        content: list[dict[str, Any]] | None = None,
        title: str | None = None,
        persona_id: str | None = None,
    ) -> str:
        """Create and select a conversation, returning its ID."""
        ...

    async def switch_conversation(
        self, unified_msg_origin: str, conversation_id: str
    ) -> None:
        """Select a conversation for the specified session."""
        ...

    async def update_conversation(
        self,
        unified_msg_origin: str,
        conversation_id: str | None = None,
        history: list[dict[str, Any]] | None = None,
        title: str | None = None,
        persona_id: str | None = None,
        token_usage: int | None = None,
        *,
        expected_revision: ConversationRevision | None = None,
    ) -> None:
        """Update an explicit or currently selected conversation."""
        ...

    async def add_message_pair(
        self,
        cid: str,
        user_message: dict[str, Any],
        assistant_message: dict[str, Any],
    ) -> None:
        """Append a user message and its assistant reply together."""
        ...

    async def append_message(
        self,
        content: str | list[dict[str, Any]],
        *,
        cid: str,
        message_id: str | None = None,
    ) -> str:
        """Append one user message and return its committed ID."""
        ...

    async def append_plugin_event(
        self,
        event_type: str,
        data: dict[str, JSONValue],
        *,
        cid: str,
        event_id: str | None = None,
    ) -> str:
        """Append a custom event in the plugin's namespace and return its ID."""
        ...

    async def fork_conversation(
        self, unified_msg_origin: str, source_event_id: str
    ) -> str:
        """Create a separate conversation from a saved context event."""
        ...

    async def delete_conversation(
        self, unified_msg_origin: str, conversation_id: str | None = None
    ) -> None:
        """Delete an explicit or currently selected conversation."""
        ...


class PersonaService(Protocol):
    """Read stored personas and resolve the effective session persona."""

    async def get_persona(self, persona_id: str) -> Persona:
        """Look up a stored persona."""
        ...

    async def get_all_personas(self) -> list[Persona]:
        """Return all stored persona snapshots in Core's order."""
        ...

    async def resolve_selected_persona(
        self, *, umo: UMO | str, platform_name: str
    ) -> tuple[str | None, Personality | None, bool]:
        """Resolve the persona selected by the effective session configuration.

        Args:
            umo: Session address, usually event.umo.
            platform_name: Adapter type, usually event.platform.type.

        Returns:
            Selected ID, public personality, and WebChat special default flag.
        """
        ...


class PluginRegistryService(Protocol):
    """Read public metadata of installed plugins."""

    async def reload(self, plugin_id: str) -> tuple[bool, str | None]:
        """Reload an installed plugin explicitly authorized by the Host."""
        ...

    async def get(self, plugin_id: str) -> context.PluginInfo | None:
        """Return public metadata of one plugin, or None when absent."""
        ...

    async def list(self) -> list[context.PluginInfo]:
        """Return public metadata of every installed plugin."""
        ...


class PluginServiceRegistry(Protocol):
    """Expose async contracts across the Runner boundary using SDK values."""

    def provide(self, *registrations: tuple[type, object]) -> None:
        """Stage contracts during startup for atomic publication by the Host."""
        ...

    def attach(self, component: object) -> None:
        """Subscribe a component to availability changes during startup."""
        ...

    async def require(
        self,
        plugin_id: str,
        service_id: str,
        *,
        timeout: float = 5,  # noqa: ASYNC109
    ) -> Any:
        """Acquire a handle valid until the provider stops or restarts."""
        ...

    async def probe(self, plugin_id: str, service_id: str) -> bool:
        """Check availability without waiting for a provider to start."""
        ...


class RenderService(Protocol):
    """Render HTML templates or text into images hosted by the Host."""

    async def html(
        self,
        template: str,
        data: Mapping[str, Any],
        *,
        options: RenderOptions | None = None,
    ) -> AssetRef:
        """Render a Jinja2 HTML template into an image asset."""
        ...

    async def text(
        self,
        text: str,
        *,
        options: TextRenderOptions | None = None,
    ) -> AssetRef:
        """Render plain text into an image asset with the default template."""
        ...


class WebService(Protocol):
    """Register plugin web routes (``ctx.web``)."""

    routes: list[WebRouteRegistration]

    def route[HandlerT: Callable[..., Any]](
        self,
        path: str,
        methods: tuple[str, ...] | list[str] = ("GET",),
        description: str = "",
    ) -> Callable[[HandlerT], HandlerT]:
        """Register one HTTP route served through the pipeline.

        Paths use the dashboard route syntax: `<name>` matches one path
        segment and `<path:name>` matches the remaining multi-segment path.
        """
        ...
