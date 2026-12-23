from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .assets import AssetRef
from .conversations import AudioPart, ContentPart, ImagePart, Message, TextPart
from .errors import CapabilityDenied, InvalidRequest, RemoteError, map_remote_error
from .protocol.codec import decode_value

if TYPE_CHECKING:
    from .context import PluginContext


def _freeze(value: Any) -> Any:
    """Freeze nested tool arguments without changing ordinary conversation DTOs."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(_freeze(item) for item in value)
    return value


def _snapshot(message: object) -> Message:
    """Expose only immutable messages with media references in request hooks."""
    if not isinstance(message, Message):
        raise InvalidRequest("expected a request Message")
    if message.content is not None and not isinstance(message.content, str):
        if not isinstance(message.content, tuple):
            raise InvalidRequest("expected a tuple of content parts")
        for part in message.content:
            if isinstance(part, TextPart) and isinstance(part.text, str):
                continue
            if not isinstance(part, (ImagePart, AudioPart)) or not isinstance(
                part.source, AssetRef
            ):
                raise InvalidRequest("request media must use AssetRef")
    if message.tool_calls:
        message = replace(message)
        object.__setattr__(message, "tool_calls", _freeze(message.tool_calls))
    return message


class LLMRequest:
    """Read-only request snapshot with edits queued for a successful hook return."""

    __slots__ = (
        "_appended",
        "_ctx",
        "_extra_count",
        "_has_prompt",
        "_history_count",
        "_input",
        "_model",
        "_ops",
        "_provider_id",
        "_request_id",
        "_streams",
        "_system_prompt",
    )

    def __init__(self, context: PluginContext, payload: Mapping[str, Any]) -> None:
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise InvalidRequest("llm_request requires a request ID")
        self._ctx: PluginContext | None = context
        self._request_id = request_id
        self._input = _snapshot(payload.get("input"))
        self._provider_id: str | None = payload.get("provider_id")
        self._model: str | None = payload.get("model")
        self._history_count: int = payload["context_count"]
        self._has_prompt: bool = payload["has_prompt"]
        self._extra_count: int = payload["input_extra_count"]
        self._appended: list[Message] = []
        self._ops: list[dict[str, Any]] = []
        self._system_prompt: str | None = None
        self._streams: dict[AsyncIterator[Any], asyncio.Future[Any]] = {}

    @property
    def input(self) -> Message:
        """Current user message, including extra content and lazy media references."""
        return self._input

    @property
    def model(self) -> str | None:
        """Model override, or None to use the provider default."""
        return self._model

    @property
    def provider_id(self) -> str | None:
        """Selected provider, if known to the Host."""
        return self._provider_id

    @property
    def context_count(self) -> int:
        """Number of history messages including pending appends."""
        return self._history_count + len(self._appended)

    def _context(self, *, write: bool = False) -> PluginContext:
        if self._ctx is None:
            raise InvalidRequest("LLM request hook has ended")
        if write and not self._ctx.capabilities.has("llm.modify"):
            raise CapabilityDenied("capability was not granted: llm.modify")
        return self._ctx

    async def get_system_prompt(self) -> str:
        """Fetch the read-only system prompt once per hook."""
        ctx = self._context()
        if self._system_prompt is None:
            prompt = await ctx._invoke_capability(
                "llm.observe", "get_system_prompt", {"request_id": self._request_id}
            )
            self._context()
            self._system_prompt = prompt
        return self._system_prompt

    async def get_contexts(self, *, limit: int, offset: int = 0) -> tuple[Message, ...]:
        """Read recent messages in chronological order.

        Args:
            limit: Maximum number of messages to return.
            offset: Number of newest messages to skip.

        Returns:
            The requested window, oldest first.

        Raises:
            ValueError: If limit is not positive or offset is negative.
        """
        if (
            type(limit) is not int
            or limit <= 0
            or type(offset) is not int
            or offset < 0
        ):
            raise ValueError("limit must be a positive integer and offset non-negative")
        end = max(0, self.context_count - offset)
        return tuple([m async for m in self._iter_range(max(0, end - limit), end)])

    def iter_contexts(self) -> AsyncGenerator[Message]:
        """Stream history oldest first without retaining earlier batches."""
        return self._iter_range(0, self.context_count)

    async def _iter_range(self, start: int, end: int) -> AsyncGenerator[Message]:
        """Read a chronological slice of Host history followed by local appends."""
        ctx = self._context()
        remaining = min(end, self._history_count) - start
        if remaining > 0:
            stream = ctx._invoke_capability_stream(
                "llm.observe",
                "get_contexts",
                {"request_id": self._request_id, "start": start, "limit": remaining},
            )
            fragments: list[str] = []
            try:
                while True:
                    self._context()
                    # Own the pending read so hook cleanup can cancel it without
                    # cancelling unrelated work in the plugin's background task.
                    read = asyncio.ensure_future(anext(stream))
                    self._streams[stream] = read
                    try:
                        batch = await read
                    except StopAsyncIteration:
                        break
                    self._context()
                    if isinstance(batch, dict):
                        if not isinstance(batch.get("fragment"), str) or not isinstance(
                            batch.get("final"), bool
                        ):
                            raise InvalidRequest("invalid context fragment")
                        fragments.append(batch["fragment"])
                        if not batch["final"]:
                            continue
                        batch = [decode_value(json.loads("".join(fragments)))]
                        fragments.clear()
                    if (
                        fragments
                        or not isinstance(batch, list)
                        or len(batch) > remaining
                    ):
                        raise InvalidRequest("invalid context batch")
                    remaining -= len(batch)
                    for message in batch:
                        self._context()
                        yield _snapshot(message)
                if fragments or remaining:
                    raise InvalidRequest("incomplete context stream")
            except RemoteError as exc:
                raise map_remote_error(exc) from exc
            finally:
                if self._streams.pop(stream, None) is not None and hasattr(
                    stream, "aclose"
                ):
                    await stream.aclose()
        for index in range(max(start, self._history_count), end):
            self._context()
            yield self._appended[index - self._history_count]

    def set_model(self, model: str | None) -> None:
        """Override the model, or reset it with None."""
        self._context(write=True)
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise InvalidRequest("model must be a non-empty string or None")
        self._model = model
        self._ops.append({"op": "set_model", "value": model})

    def set_provider(self, provider_id: str, *, model: str | None = None) -> None:
        """Select a provider, resetting any previous model override by default."""
        self._context(write=True)
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise InvalidRequest("provider_id must be a non-empty string")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise InvalidRequest("model must be a non-empty string or None")
        self._provider_id = provider_id
        self._model = model
        self._ops.append(
            {"op": "set_provider", "provider_id": provider_id, "model": model}
        )

    def set_prompt(self, prompt: str) -> None:
        """Replace only the prompt, keeping extra user content and attachments."""
        self._context(write=True)
        if not isinstance(prompt, str):
            raise InvalidRequest("prompt must be a string")
        content = self.input.content
        rest = content[int(self._has_prompt) :] if isinstance(content, tuple) else ()
        parts = (TextPart(prompt),) + rest if prompt else rest
        self._input = replace(self.input, content=parts if rest else prompt)
        self._has_prompt = bool(prompt)
        self._ops.append({"op": "set_prompt", "value": prompt})

    def append_user_content(self, content: str | ContentPart) -> None:
        """Append text or an asset to the user message before its attachments."""
        self._context(write=True)
        part = TextPart(content) if isinstance(content, str) else content
        if isinstance(part, TextPart) and (
            not isinstance(part.text, str) or not part.text.strip()
        ):
            raise InvalidRequest("user content must not be empty")
        parts = self.input.content or ()
        if isinstance(parts, str):
            parts = (TextPart(parts),)
        index = int(self._has_prompt) + self._extra_count
        self._input = _snapshot(
            replace(self.input, content=parts[:index] + (part,) + parts[index:])
        )
        self._extra_count += 1
        self._ops.append({"op": "append_user_content", "value": part})

    def append_context(self, message: Message) -> None:
        """Append a user or assistant history message without tool calls."""
        self._context(write=True)
        if (
            not isinstance(message, Message)
            or message.role not in ("user", "assistant")
            or message.tool_calls is not None
            or message.tool_call_id is not None
        ):
            raise InvalidRequest(
                "expected a user or assistant Message without tool calls"
            )
        message = _snapshot(message)
        content = message.content
        if not content or (
            not content.strip()
            if isinstance(content, str)
            else all(isinstance(p, TextPart) and not p.text.strip() for p in content)
        ):
            raise InvalidRequest("context content must not be empty")
        self._appended.append(message)
        self._ops.append({"op": "append_context", "value": message})

    async def _close(self) -> None:
        """Release retained iterators even if the plugin only read one message."""
        self._ctx = None
        while self._streams:
            stream, read = self._streams.popitem()
            if not read.done():
                read.cancel()
                await asyncio.gather(read, return_exceptions=True)
            if hasattr(stream, "aclose"):
                await stream.aclose()

    def _write_ops(self) -> list[dict[str, Any]]:
        return self._ops
