from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import uuid
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .._version import __version__
from ..capabilities import (
    DEFAULT_CAPABILITY_IDS,
    CapabilityGrant,
    CapabilitySet,
)
from ..errors import (
    CapabilityDenied,
    Conflict,
    HostUnavailable,
    InvalidRequest,
    NotFound,
    RemotePluginError,
)
from ..events import MessageEvent
from ..protocol import (
    PROTOCOL_VERSION,
    AckFrame,
    CancelFrame,
    ErrorFrame,
    ProtocolFrame,
    RequestFrame,
    ResponseFrame,
    YieldFrame,
    decode_frame,
    decode_result,
    decode_value,
    encode_frame,
    encode_value,
)
from ..registration import HandlerKind
from ..resources import SkillSpec, parse_skills
from ..results import EventResult, Propagation
from ..tools import ToolCallContext
from .compatibility import check_sdk_version
from .metadata import load_metadata
from .peer import STREAM_WINDOWS, Peer
from .transport import FrameTransport

HostCapabilityHandler = Callable[
    [CapabilityGrant, str, Mapping[str, Any]],
    Awaitable[Any],
]


@dataclass(frozen=True, slots=True)
class HandlerDescriptor:
    """Describe one remotely registered plugin handler."""

    id: str
    kind: HandlerKind
    description: str | None
    priority: int
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Freeze handler details after construction."""
        object.__setattr__(self, "details", MappingProxyType(dict(self.details)))


@dataclass(frozen=True, slots=True)
class PluginHandshake:
    """Contain negotiated plugin and handler metadata."""

    protocol_version: int
    plugin_id: str
    name: str
    version: str
    schema_version: int
    handlers: tuple[HandlerDescriptor, ...]
    capabilities: tuple[str, ...]
    # A compatible Runner upgrade need not change the registered declarations.
    sdk_version: str = field(compare=False)
    web_routes: tuple[dict[str, Any], ...] = ()
    services: tuple[tuple[str, list[str]], ...] = ()
    components: tuple[list[dict[str, str]], ...] = ()
    skills: tuple[SkillSpec, ...] = field(default=(), compare=False)


class PluginClient:
    """Run one plugin's bidirectional RPC session over an ordered frame channel."""

    def __init__(
        self,
        transport: FrameTransport | Callable[[], Awaitable[FrameTransport]],
        *,
        plugin_root: Path | None = None,
        timeout: float = 10.0,
        logger: logging.Logger | None = None,
        capability_handler: HostCapabilityHandler | None = None,
        start_timeout: float | None = None,
        on_protocol_error: Callable[[], None] | None = None,
    ) -> None:
        """Configure one Host-side protocol peer.

        Args:
            transport: A bound channel or a factory for a lazily opened channel.
            plugin_root: Local manifest directory for checking declared grants.
                Without a local checkout the Host supplies the effective grants.
            timeout: Default RPC and shutdown deadline in seconds.
            logger: Destination for protocol diagnostics.
            capability_handler: Dispatcher for authorized Runner-to-Host calls.
            start_timeout: Initialization deadline in seconds. Defaults to timeout.
            on_protocol_error: Notify the channel owner if frame decoding fails.
        """
        self.plugin_root: Path | None = (
            plugin_root.resolve() if plugin_root is not None else None
        )
        self._connect = transport if callable(transport) else None
        self._transport = None if callable(transport) else transport
        self._on_protocol_error = on_protocol_error
        self.start_timeout: float = (
            start_timeout if start_timeout is not None else timeout
        )
        self.timeout = timeout
        self.logger: logging.Logger = logger or logging.getLogger(
            "astrbot.plugin_runner"
        )
        self.capability_handler = capability_handler
        self.handshake: PluginHandshake | None = None
        self.astrbot_version: str | None = None
        self.sdk_versions = f"=={__version__}"
        self.invocation_id_provider: Callable[[], str | None] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._peer: Peer | None = None
        self._granted_capabilities = CapabilitySet()
        self._streams: dict[
            str,
            asyncio.Queue[ProtocolFrame | Exception],
        ] = {}
        self._capability_stream_acks: dict[
            str,
            asyncio.Queue[int | Exception],
        ] = {}
        self._started = False

    async def start(
        self,
        *,
        config: Any = None,
        granted_capabilities: CapabilitySet | None = None,
    ) -> PluginHandshake:
        """Start the Runner and negotiate protocol and plugin metadata.

        Args:
            config: Validated plugin configuration.
            granted_capabilities: Capabilities granted by the user.

        Returns:
            Negotiated plugin handshake.

        Raises:
            Conflict: The client has already started.
            HostUnavailable: The Runner cannot start or exits during initialization.
            InvalidRequest: The Runner returns malformed handshake data.
            RemotePluginError: Plugin loading or startup fails remotely.
        """
        if self._started:
            raise Conflict("plugin client is already started")
        self._started = True

        try:
            grants = self._compute_grants(granted_capabilities)
            self._granted_capabilities = grants
            if self._connect is not None:
                self._transport = await self._connect()
            if not self.is_running:
                raise HostUnavailable("plugin Runner channel is closed")
            self._peer = Peer(
                send=self._send,
                request_handler=self._handle_runner_request,
                request_id_prefix="host:",
                remote_error_factory=RemotePluginError,
                internal_error_code="HOST_RUNTIME_ERROR",
            )
            self._reader_task = asyncio.create_task(self._read_frames())
            try:
                result = await self._request(
                    "initialize",
                    {
                        "protocol_versions": [PROTOCOL_VERSION],
                        "sdk_versions": self.sdk_versions,
                        "astrbot_version": self.astrbot_version,
                        "remote": self.plugin_root is None,
                        "config": encode_value(config),
                        "capabilities": [
                            {
                                "id": grant.id,
                                "scope": encode_value(grant.scope),
                            }
                            for grant in grants.values()
                        ],
                    },
                )
            except TimeoutError as exc:
                # asyncio.TimeoutError stringifies to an empty message; report
                # which phase timed out so slow plugin imports/initializers
                # (e.g. dataset downloads) are diagnosable.
                raise HostUnavailable(
                    "plugin Runner did not finish initialization within "
                    f"{self.start_timeout:g}s (slow plugin import or initialize)"
                ) from exc
            if isinstance(result, Mapping) and result.get("skills"):
                self.handshake = await asyncio.to_thread(self._parse_handshake, result)
            else:
                self.handshake = self._parse_handshake(result)
            return self.handshake
        except (Exception, asyncio.CancelledError):
            await self.close()
            raise

    def _compute_grants(
        self,
        granted_capabilities: CapabilitySet | None,
    ) -> CapabilitySet:
        """Restrict local grants to the manifest and add SDK defaults."""
        requested = granted_capabilities or CapabilitySet()
        declared = (
            load_metadata(self.plugin_root).capabilities.all_ids
            if self.plugin_root is not None
            else set(requested)
        )
        allowed = declared | DEFAULT_CAPABILITY_IDS
        return CapabilitySet(
            [grant for grant in requested.values() if grant.id in allowed]
            + [
                CapabilityGrant(id=capability_id)
                for capability_id in sorted(
                    DEFAULT_CAPABILITY_IDS.difference(requested)
                )
            ]
        )

    async def invoke(
        self,
        handler_id: str,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncGenerator[EventResult | None, None]:
        """Invoke a remote handler while preserving yield acknowledgements.

        Args:
            handler_id: Registered handler ID.
            *args: Positional handler arguments.
            **kwargs: Keyword handler arguments.

        Yields:
            Decoded handler results. Requesting the next item acknowledges the
            previous yield and resumes the remote generator.

        Raises:
            HostUnavailable: The Runner is not running or disconnects.
            InvalidRequest: The Runner sends an invalid stream sequence.
            RemotePluginError: The remote handler fails.
        """
        if not self.is_running:
            raise HostUnavailable("plugin Runner is not running")

        invocation_id = f"host-invoke:{uuid.uuid4().hex}"
        event = next((arg for arg in args if isinstance(arg, MessageEvent)), None)
        queue: asyncio.Queue[ProtocolFrame | Exception] = asyncio.Queue()
        self._streams[invocation_id] = queue
        completed = False
        expected_sequence = 0
        try:
            await self._send(
                RequestFrame(
                    id=invocation_id,
                    method="invoke",
                    params={
                        "handler_id": handler_id,
                        "args": [encode_value(value) for value in args],
                        "kwargs": {
                            key: encode_value(value) for key, value in kwargs.items()
                        },
                    },
                )
            )
            while True:
                frame = await queue.get()
                if isinstance(frame, Exception):
                    raise frame
                if isinstance(frame, YieldFrame):
                    expected_sequence += 1
                    if frame.sequence != expected_sequence:
                        raise InvalidRequest("remote yield sequence does not match")
                    result = decode_result(frame.result)
                    stopped = (
                        result is not None and result.propagation is Propagation.STOP
                    )
                    if stopped:
                        completed = True
                        if event is not None and frame.event_extra:
                            event._state.extra_writes.update(frame.event_extra)
                    yield result
                    if stopped:
                        return
                    await self._send(
                        AckFrame(
                            id=invocation_id,
                            sequence=frame.sequence,
                        )
                    )
                elif isinstance(frame, ResponseFrame):
                    completed = True
                    # Only ordinary returns can be carried by the terminal frame.
                    # Keep extras pending until the caller consumes the result.
                    if frame.result is not None:
                        if (
                            not isinstance(frame.result, dict)
                            or "return" not in frame.result
                        ):
                            raise InvalidRequest("invalid handler return frame")
                        yield decode_result(frame.result["return"])
                    if event is not None and frame.event_extra:
                        event._state.extra_writes.update(frame.event_extra)
                    return
                elif isinstance(frame, ErrorFrame):
                    completed = True
                    raise RemotePluginError(frame.code, frame.message)
                else:
                    raise InvalidRequest(
                        f"unexpected invocation frame: {type(frame).__name__}"
                    )
        finally:
            self._streams.pop(invocation_id, None)
            if not completed and self.is_running:
                with contextlib.suppress(HostUnavailable):
                    await self._send(CancelFrame(id=invocation_id))

    async def invoke_web(
        self,
        request: Any,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Invoke one remote web route and stream the response.

        Yields the response info first (``{"info": WebResponseInfo}``),
        then body chunks (``{"chunk": bytes}``); each consumed item sends
        the acknowledgement that resumes the remote stream (backpressure).
        """
        async for item in self._invoke_stream(
            {
                "web": True,
                "request": encode_value(request),
            },
        ):
            yield item

    async def _invoke_stream(
        self,
        params: Mapping[str, Any],
    ) -> AsyncGenerator[Any, None]:
        """Run one streaming invocation and yield decoded items."""
        if not self.is_running:
            raise HostUnavailable("plugin Runner is not running")
        invocation_id = f"host-invoke:{uuid.uuid4().hex}"
        queue: asyncio.Queue[ProtocolFrame | Exception] = asyncio.Queue()
        self._streams[invocation_id] = queue
        completed = False
        expected_sequence = 0
        try:
            await self._send(
                RequestFrame(
                    id=invocation_id,
                    method="invoke",
                    params=dict(params),
                )
            )
            while True:
                frame = await queue.get()
                if isinstance(frame, Exception):
                    raise frame
                if isinstance(frame, YieldFrame):
                    expected_sequence += 1
                    if frame.sequence != expected_sequence:
                        raise InvalidRequest("remote yield sequence does not match")
                    yield decode_value(frame.result)
                    await self._send(
                        AckFrame(id=invocation_id, sequence=frame.sequence)
                    )
                elif isinstance(frame, ResponseFrame):
                    completed = True
                    return
                elif isinstance(frame, ErrorFrame):
                    completed = True
                    raise RemotePluginError(frame.code, frame.message)
                else:
                    raise InvalidRequest(
                        f"unexpected invocation frame: {type(frame).__name__}"
                    )
        finally:
            self._streams.pop(invocation_id, None)
            if not completed and self.is_running:
                with contextlib.suppress(HostUnavailable):
                    await self._send(CancelFrame(id=invocation_id))

    def invoke_views(
        self,
        operation: str,
        page: str | None = None,
        path: str | None = None,
        *,
        digests: bool = False,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Fetch the View manifest or stream one View file.

        Args:
            operation: One of manifest, read or icon.
            page: Page name for read or icon.
            path: File path within a page or a declared plugin icon.
            digests: Include file digests and icons in the manifest.

        Returns:
            An acknowledged stream of manifest or file data.
        """
        params: dict[str, Any] = {"operation": operation}
        if page is not None:
            params["page"] = page
        if path is not None:
            params["path"] = path
        if digests:
            params["digests"] = True
        return self._invoke_stream({"views": params})

    def invoke_skill(
        self, name: str, path: str
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Stream one file listed in the remote Skill handshake.

        Args:
            name: Skill name from the handshake.
            path: Relative path within the Skill.

        Returns:
            Response metadata followed by acknowledged file chunks.
        """
        return self._invoke_stream({"skill": {"name": name, "path": path}})

    async def invoke_tool(
        self,
        handler_id: str,
        call: ToolCallContext,
        args: Mapping[str, Any],
    ) -> Any:
        """Invoke one remote tool handler and return its result.

        Args:
            handler_id: Registered tool handler ID.
            call: Tool call context forwarded to the plugin.
            args: Tool arguments supplied by the LLM.

        Returns:
            Decoded handler result.
        """
        result = await self._request(
            "invoke_tool",
            {
                "handler_id": handler_id,
                "context": encode_value(call),
                "args": encode_value(dict(args)),
            },
            event=call.event,
        )
        return decode_value(result)

    async def invoke_hook(
        self,
        handler_id: str,
        event: MessageEvent | None,
        stage: str,
        payload: Mapping[str, Any],
    ) -> Any:
        """Invoke one remote Pipeline hook handler.

        Args:
            handler_id: Registered hook handler ID.
            event: SDK MessageEvent for the hook, or None.
            stage: Hook stage name.
            payload: Stage DTO snapshot fields.

        Returns:
            Dict with write ops and an optional decision.
        """
        result = await self._request(
            "invoke_hook",
            {
                "handler_id": handler_id,
                "event": encode_value(event),
                "stage": stage,
                "payload": encode_value(dict(payload), allow_unknown=True),
            },
            event=None if stage == "llm_chunk" else event,
        )
        return decode_value(result)

    async def invoke_service(self, **params: Any) -> Any:
        """Invoke a declared method or notify an attached component."""
        encoded = {key: encode_value(value) for key, value in params.items()}
        return decode_value(await self._request("invoke_service", encoded))

    async def ping(self) -> Any:
        """Probe Runner liveness; returns its protocol version payload."""
        return await self._request("ping", {})

    async def reconfigure(self, config: Any) -> None:
        """Replace the configuration of the loaded plugin.

        Args:
            config: Values loaded from the Host's plugin configuration file.
        """
        await self._request("reconfigure", {"config": encode_value(config)})

    async def session_consider(
        self,
        event: Any,
        *,
        timeout: float = 1.0,  # noqa: ASYNC109
    ) -> Mapping[str, Any]:
        """Ask the Runner which of its session waiters match one event.

        Args:
            event: SDK MessageEvent to test against local session filters.
            timeout: Round-trip budget in seconds; kept short because this
                runs inside the inbound message pipeline.

        Returns:
            Mapping with a ``matches`` list of waiter_id/key pairs.
        """
        result = await self._request(
            "session_consider",
            {"event": encode_value(event)},
            timeout=timeout,
        )
        return result or {}

    async def session_matched(self, waiter_id: str, event: Any) -> None:
        """Deliver one claimed inbound event to a Runner session waiter.

        Args:
            waiter_id: Runner-side waiter identifier.
            event: SDK MessageEvent to queue for the waiter.
        """
        await self._request(
            "session_matched",
            {"waiter_id": waiter_id, "event": encode_value(event)},
        )

    async def session_timeout(self, waiter_id: str) -> None:
        """Fail one Runner session waiter with TimeoutError.

        Args:
            waiter_id: Runner-side waiter identifier.
        """
        await self._request("session_timeout", {"waiter_id": waiter_id})

    @property
    def is_running(self) -> bool:
        """Whether the peer has a live frame channel."""
        return (
            self._started and self._transport is not None and not self._transport.closed
        )

    async def close(self) -> None:
        """Release this channel without controlling the backing process."""
        transport = self._transport
        try:
            if self.handshake is not None and self.is_running:
                with contextlib.suppress(
                    HostUnavailable, RemotePluginError, TimeoutError
                ):
                    await asyncio.wait_for(
                        self._request("shutdown", {}),
                        timeout=self.timeout,
                    )
        finally:
            self._started = False
            self._transport = None
            self.handshake = None
            self._granted_capabilities = CapabilitySet()
            if self._peer is not None:
                await self._peer.close(HostUnavailable("plugin Runner is closed"))
                self._peer = None
            if self._reader_task is not None:
                self._reader_task.cancel()
                await asyncio.gather(self._reader_task, return_exceptions=True)
                self._reader_task = None
            if transport is not None:
                await transport.close()

    async def _request(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout: float | None = None,  # noqa: ASYNC109
        event: MessageEvent | None = None,
    ) -> Any:
        """Send one request and wait for its final response.

        Args:
            method: Runner method name.
            params: JSON-compatible request parameters.
            timeout: Optional per-request timeout override in seconds.
            event: Event snapshot that receives successful extra writes.

        Returns:
            Successful response result.

        Raises:
            HostUnavailable: The Runner disconnects.
            RemotePluginError: The Runner returns an error frame.
            TimeoutError: The request exceeds the configured timeout.
        """
        peer = self._peer
        if peer is None:
            raise HostUnavailable("plugin Runner is not running")
        if method == "initialize":
            effective = self.start_timeout
        elif method in {"invoke_hook", "invoke_tool"}:
            # Core owns these deadlines. Peer forwards caller cancellation.
            effective = None
        else:
            effective = timeout if timeout is not None else self.timeout

        def consume_response(frame: ResponseFrame) -> None:
            if event is not None and frame.event_extra:
                event._state.extra_writes.update(frame.event_extra)

        return await peer.request(
            method,
            params,
            timeout_seconds=effective,
            on_response=consume_response if event is not None else None,
        )

    async def _handle_runner_request(self, frame: RequestFrame) -> Any:
        """Authorize and dispatch one Runner-to-Host capability call.

        Args:
            frame: Request received from this client's bound Runner connection.

        Returns:
            Encoded Host capability result.

        Raises:
            InvalidRequest: The request method or payload is malformed.
            CapabilityDenied: The capability is not granted on this connection.
            NotFound: No Host capability dispatcher is configured.
        """
        if frame.method != "capability.invoke":
            raise InvalidRequest(f"unknown Host method: {frame.method}")

        capability_id = frame.params.get("capability")
        operation = frame.params.get("operation")
        payload = decode_value(frame.params.get("input", {}))
        if (
            not isinstance(capability_id, str)
            or not capability_id
            or not isinstance(operation, str)
            or not operation
            or not isinstance(payload, Mapping)
        ):
            raise InvalidRequest("Host capability request is invalid")

        grant = self._granted_capabilities.get(capability_id)
        if grant is None:
            raise CapabilityDenied(f"capability was not granted: {capability_id}")
        if self.capability_handler is None:
            raise NotFound("Host capability dispatcher is unavailable")
        result = await self.capability_handler(grant, operation, payload)
        if inspect.isasyncgen(result) or isinstance(result, AsyncIterator):
            # The Runner signals support. Only the Host selects the limits.
            windows: tuple[tuple[int, int], ...] = ()
            if frame.params.get("pipelined") is True:
                windows = STREAM_WINDOWS.get((capability_id, operation), ())
            return await self._stream_capability_result(
                frame.id, result, windows=windows
            )
        return encode_value(result)

    async def _stream_capability_result(
        self,
        request_id: str,
        stream: AsyncIterator[Any],
        *,
        windows: tuple[tuple[int, int], ...] = (),
    ) -> None:
        """Send one async-generator capability result as a YieldFrame stream.

        Send the first item alone and wait for all acknowledgements before success.

        Args:
            request_id: ID of the triggering capability request.
            stream: Async iterator of stream items.
            windows: Frame and byte limits after successive acknowledgements.
                An empty sequence keeps delivery strictly one item at a time.

        Returns:
            None, which becomes the final ResponseFrame result.
        """
        ack_queue: asyncio.Queue[int | Exception] = asyncio.Queue()
        self._capability_stream_acks[request_id] = ack_queue
        sequence = 0
        window = 1
        byte_limit = 32 * 1024
        pending: deque[int] = deque()
        outstanding = 0
        finished = False
        try:
            while not finished:
                try:
                    item = await anext(stream)
                except StopAsyncIteration:
                    finished = True
                else:
                    sequence += 1
                    size = await self._send(
                        YieldFrame(
                            id=request_id, sequence=sequence, result=encode_value(item)
                        )
                    )
                    pending.append(size)
                    outstanding += size
                # An unusually large message may cross the byte watermark.
                # No further reads are allowed until it drains.
                while pending and (
                    finished or len(pending) >= window or outstanding >= byte_limit
                ):
                    acked = await ack_queue.get()
                    if isinstance(acked, Exception):
                        raise acked
                    if acked != sequence - len(pending) + 1:
                        raise InvalidRequest(
                            "capability stream ack sequence does not match"
                        )
                    outstanding -= pending.popleft()
                    if acked <= len(windows):
                        window, byte_limit = windows[acked - 1]
            return None
        finally:
            self._capability_stream_acks.pop(request_id, None)
            if close := getattr(stream, "aclose", None):
                await close()

    def _parse_handshake(self, result: Any) -> PluginHandshake:
        """Validate an initialize response.

        Args:
            result: Raw initialize result.

        Returns:
            Validated plugin handshake.

        Raises:
            InvalidRequest: The initialize result is malformed or unsupported.
        """
        if not isinstance(result, Mapping):
            raise InvalidRequest("initialize result must be an object")
        plugin = result.get("plugin")
        raw_handlers = result.get("handlers")
        raw_capabilities = result.get("capabilities")
        protocol_version = result.get("protocol_version")
        if (
            not isinstance(plugin, Mapping)
            or not isinstance(raw_handlers, list)
            or not isinstance(raw_capabilities, list)
            or type(protocol_version) is not int
        ):
            raise InvalidRequest("initialize result is incomplete")

        if protocol_version != PROTOCOL_VERSION:
            raise InvalidRequest("Runner selected an unsupported protocol version")
        sdk_version = check_sdk_version(
            result.get("sdk_version"), self.sdk_versions, logger=self.logger
        )

        plugin_id = plugin.get("id")
        name = plugin.get("name")
        version = plugin.get("version")
        schema_version = plugin.get("schema_version")
        if (
            not isinstance(plugin_id, str)
            or not plugin_id
            or not isinstance(name, str)
            or not name
            or not isinstance(version, str)
            or not version
            or type(schema_version) is not int
            or schema_version != 2
            or not all(isinstance(item, str) for item in raw_capabilities)
        ):
            raise InvalidRequest("initialize plugin metadata is invalid")

        web_routes = result.get("web_routes")
        if web_routes is None:
            web_routes = []
        if not isinstance(web_routes, list):
            raise InvalidRequest("initialize web_routes must be a list")

        handlers: list[HandlerDescriptor] = []
        try:
            for raw_handler in raw_handlers:
                if not isinstance(raw_handler, Mapping):
                    raise InvalidRequest("handler descriptor must be an object")
                handler_id = raw_handler.get("id")
                kind = raw_handler.get("kind")
                priority = raw_handler.get("priority")
                details = raw_handler.get("details", {})
                description = raw_handler.get("description")
                if (
                    not isinstance(handler_id, str)
                    or not handler_id
                    or not isinstance(kind, str)
                    or type(priority) is not int
                    or not isinstance(details, Mapping)
                    or not (description is None or isinstance(description, str))
                ):
                    raise InvalidRequest("handler descriptor is invalid")
                handlers.append(
                    HandlerDescriptor(
                        id=handler_id,
                        kind=HandlerKind(kind),
                        description=description,
                        priority=priority,
                        details=details,
                    )
                )
        except ValueError as exc:
            raise InvalidRequest("handler kind is unsupported") from exc

        raw_skills = result.get("skills", [])
        if raw_skills and (
            self.plugin_root is not None
            or "skill.provide" not in self._granted_capabilities
            or "skill.provide" not in raw_capabilities
        ):
            raise InvalidRequest("Runner advertised unauthorized Skills")
        return PluginHandshake(
            protocol_version=protocol_version,
            sdk_version=sdk_version,
            plugin_id=plugin_id,
            name=name,
            version=version,
            schema_version=schema_version,
            handlers=tuple(handlers),
            capabilities=tuple(raw_capabilities),
            web_routes=tuple(dict(item) for item in web_routes),
            services=tuple(result.get("services", {}).items()),
            components=tuple(result.get("components", ())),
            skills=parse_skills(raw_skills),
        )

    async def _send(
        self,
        frame: ProtocolFrame,
    ) -> int:
        """Write one Host peer frame to the Runner.

        Args:
            frame: Frame to send.

        Returns:
            Serialized message size for flow control.

        Raises:
            HostUnavailable: The Runner transport is closed.
        """
        transport = self._transport
        if transport is None or not self.is_running:
            raise HostUnavailable("plugin Runner is not running")
        if (
            isinstance(frame, RequestFrame)
            and frame.method.startswith("invoke")
            and self.invocation_id_provider is not None
            and (call_id := self.invocation_id_provider())
        ):
            frame = replace(frame, invocation_id=call_id)
        data = encode_frame(frame)
        await transport.write(data)
        return len(data)

    async def _read_frames(self) -> None:
        """Dispatch Runner frames to peer calls and invocations."""
        transport = self._transport
        peer = self._peer
        if transport is None or peer is None:
            return
        failure: Exception = HostUnavailable("plugin Runner disconnected")
        try:
            while (line := await transport.read()) is not None:
                frame = decode_frame(line)
                if await peer.receive(frame):
                    continue
                if isinstance(frame, CancelFrame):
                    # The stream may have finished while cancellation was in flight.
                    continue
                if isinstance(frame, (ErrorFrame, ResponseFrame, YieldFrame)):
                    queue = self._streams.get(frame.id)
                    if queue is not None:
                        queue.put_nowait(frame)
                        continue
                    self.logger.debug(
                        "Ignoring late Runner frame for completed invocation %s",
                        frame.id,
                    )
                    continue
                if isinstance(frame, AckFrame):
                    ack_queue = self._capability_stream_acks.get(frame.id)
                    if ack_queue is not None:
                        ack_queue.put_nowait(frame.sequence)
                        continue
                    self.logger.debug(
                        "Ignoring late Runner ack for %s",
                        frame.id,
                    )
                    continue
                raise InvalidRequest(f"Runner cannot send {type(frame).__name__}")
        except Exception as exc:
            failure = exc
            if self._on_protocol_error is not None:
                self._on_protocol_error()
            await transport.close()
        finally:
            await peer.close(failure)
            for queue in list(self._streams.values()):
                queue.put_nowait(failure)
