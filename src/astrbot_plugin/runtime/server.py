from __future__ import annotations

import asyncio
import contextlib
import inspect
import uuid
from collections.abc import AsyncGenerator, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .._version import __version__
from ..capabilities import CapabilityGrant, CapabilitySet
from ..errors import (
    AstrBotSDKError,
    HostUnavailable,
    InvalidPluginDefinition,
    InvalidRequest,
    RemoteHostError,
)
from ..events import MessageEvent
from ..protocol import (
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    AckFrame,
    CancelFrame,
    ErrorFrame,
    ProtocolFrame,
    RequestFrame,
    ResponseFrame,
    YieldFrame,
    decode_frame,
    decode_value,
    encode_frame,
    encode_result,
    encode_value,
)
from ..protocol.frames import _FrameTooLarge
from ..registration import (
    HandlerKind,
    HandlerRegistration,
    _is_message_event_annotation,
)
from ..resources import SkillSpec, scan_skills
from ..results import Propagation
from ..services import SessionService
from ..tools import tool_params_schema
from .compatibility import check_sdk_version
from .loader import LoadedPlugin, load_plugin
from .peer import STREAM_WINDOWS, Peer
from .transport import FrameTransport

_SUPPORTED_PARAM_TYPES = {"str": str, "int": int, "float": float, "bool": bool}


def _command_params_schema(registration: HandlerRegistration) -> list[dict[str, Any]]:
    """Build the Host-facing parameter schema for one command handler.

    Args:
        registration: Discovered command handler registration.

    Returns:
        Ordered parameter schema entries for the protocol handshake.

    Raises:
        InvalidPluginDefinition: The signature cannot be forwarded by the Host.
    """
    signature = registration.spec._command_signature
    assert signature is not None
    if signature.event is not None and signature.event.kind not in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        raise InvalidPluginDefinition(
            "the MessageEvent injection must accept a positional argument"
        )

    schema: list[dict[str, Any]] = []
    for param in signature.params:
        if param.name == "event":
            raise InvalidPluginDefinition(
                "the 'event' parameter name is reserved for the MessageEvent injection"
            )
        if param.kind in (
            inspect.Parameter.VAR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        ):
            continue
        if param.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise InvalidPluginDefinition(
                f"command parameter {param.name!r} must accept a keyword argument"
            )
        if param.name in {"handler", "handler_id"}:
            raise InvalidPluginDefinition(
                f"the parameter name {param.name!r} is reserved for command forwarding"
            )
        if _is_message_event_annotation(param.annotation):
            raise InvalidPluginDefinition(
                "the MessageEvent injection must be the first handler parameter"
            )
        annotation = param.annotation
        param_type = None
        if annotation in _SUPPORTED_PARAM_TYPES.values():
            param_type = annotation
        elif isinstance(annotation, str):
            param_type = _SUPPORTED_PARAM_TYPES.get(annotation)

        has_default = param.default is not inspect.Parameter.empty
        if not has_default and schema and not schema[-1]["required"]:
            raise InvalidPluginDefinition(
                f"required command parameter {param.name!r} follows a default"
            )
        if param_type is None and has_default:
            default_type = type(param.default)
            if default_type in _SUPPORTED_PARAM_TYPES.values():
                param_type = default_type
        if param_type is None:
            raise InvalidPluginDefinition(
                f"command parameter {param.name!r} of handler {registration.id!r} "
                "must use str, int, float or bool"
            )
        if has_default and (
            not isinstance(param.default, param_type)
            or (param_type is int and isinstance(param.default, bool))
        ):
            raise InvalidPluginDefinition(
                f"default of command parameter {param.name!r} does not match "
                f"its {param_type.__name__} annotation"
            )
        schema.append(
            {
                "name": param.name,
                "type": param_type.__name__,
                "required": not has_default,
                "default": param.default if has_default else None,
            }
        )
    return schema


class PluginServer:
    """Serve one plugin over its assigned protocol channel."""

    def __init__(
        self,
        plugin_root: Path,
        *,
        transport: FrameTransport,
        data_dir: Path | None = None,
    ) -> None:
        """Prepare a Runner-side peer without opening a process or socket.

        Args:
            plugin_root: Plugin repository root.
            transport: Ordered channel connected to the Host.
            data_dir: Local path assigned by the process launcher, never by RPC.
        """
        self.plugin_root: Path = plugin_root.resolve()
        self._data_dir = data_dir
        self._transport = transport
        self.loaded_plugin: LoadedPlugin | None = None
        self._peer = Peer(
            send=self._send,
            request_handler=self._handle_request,
            request_id_prefix="runner:",
            remote_error_factory=RemoteHostError,
            internal_error_code="PLUGIN_RUNTIME_ERROR",
        )
        self._invocations: dict[
            str,
            tuple[asyncio.Task[None], asyncio.Queue[int]],
        ] = {}
        self._capability_streams: dict[
            str,
            asyncio.Queue[ProtocolFrame | Exception],
        ] = {}
        self._initializing = False
        self._closing = False

    async def serve(self) -> None:
        """Read frames until shutdown or EOF.

        Raises:
            BrokenPipeError: The Host closes the channel during a write.
        """
        try:
            while not self._closing:
                line = await self._transport.read()
                if line is None:
                    break
                if len(line) > MAX_FRAME_BYTES:
                    await self._send(
                        ErrorFrame(
                            id="protocol",
                            code=InvalidRequest.code,
                            message="protocol frame exceeds the size limit",
                        )
                    )
                    break
                frame = None
                try:
                    frame = decode_frame(line)
                    if (
                        isinstance(frame, RequestFrame)
                        and frame.invocation_id
                        and self.loaded_plugin is not None
                    ):
                        self.loaded_plugin.instance.context.logger.debug(
                            "Host invocation=%s method=%s",
                            frame.invocation_id,
                            frame.method,
                        )
                    if isinstance(frame, RequestFrame) and frame.method == "invoke":
                        if self.loaded_plugin is None:
                            raise InvalidRequest("Runner is not initialized")
                        if frame.id in self._invocations:
                            raise InvalidRequest(f"duplicate invocation id: {frame.id}")
                        acknowledgements: asyncio.Queue[int] = asyncio.Queue()
                        task = asyncio.create_task(
                            self._run_stream_invocation(frame, acknowledgements)
                            if any(
                                key in frame.params for key in ("web", "views", "skill")
                            )
                            else self._run_invocation(frame, acknowledgements)
                        )
                        self._invocations[frame.id] = (task, acknowledgements)

                        # A cancellation can arrive before the coroutine starts.
                        def forget_invocation(
                            _: asyncio.Task[None], key: str = frame.id
                        ) -> None:
                            self._invocations.pop(key, None)

                        task.add_done_callback(forget_invocation)
                    elif await self._peer.receive(frame):
                        continue
                    elif isinstance(frame, AckFrame):
                        invocation = self._invocations.get(frame.id)
                        if invocation is not None:
                            invocation[1].put_nowait(frame.sequence)
                    elif isinstance(frame, CancelFrame):
                        invocation = self._invocations.get(frame.id)
                        if invocation is not None:
                            invocation[0].cancel()
                    elif isinstance(frame, (YieldFrame, ResponseFrame, ErrorFrame)):
                        queue = self._capability_streams.get(frame.id)
                        if queue is not None:
                            queue.put_nowait(frame)
                        # Late frames for finished streams are dropped.
                    else:
                        raise InvalidRequest(f"Host cannot send {type(frame).__name__}")
                except Exception as exc:
                    code = (
                        exc.code
                        if isinstance(exc, AstrBotSDKError)
                        else "PLUGIN_RUNTIME_ERROR"
                    )
                    await self._send(
                        ErrorFrame(
                            id=getattr(frame, "id", "protocol"),
                            code=code,
                            message=str(exc),
                        )
                    )
        finally:
            await self._stop_plugin()
            await self._peer.close()

    async def _send(
        self,
        frame: ProtocolFrame,
    ) -> None:
        """Write one Runner peer frame atomically.

        Args:
            frame: Frame to send to the Host.
        """
        await self._transport.write(encode_frame(frame))

    async def _handle_request(self, frame: RequestFrame) -> Any:
        """Dispatch one generic Host-to-Runner request.

        Args:
            frame: Request to dispatch.

        Returns:
            Request result encoded by the Peer.

        Raises:
            InvalidRequest: The method is unknown or invalid for the current state.
        """
        if frame.method == "ping":
            # Liveness probe for the Host supervisor; also serves as the
            # capability probe for future non-Python runners.
            return {"protocol_version": PROTOCOL_VERSION}
        if frame.method == "initialize":
            return await self._initialize(frame)
        if frame.method == "invoke_service":
            if self.loaded_plugin is None or self._initializing:
                raise InvalidRequest("Runner is not initialized")
            return encode_value(
                await self.loaded_plugin._service_registry._dispatch(
                    decode_value(dict(frame.params))
                )
            )
        if frame.method == "reconfigure":
            if self.loaded_plugin is None:
                raise InvalidRequest("Runner is not initialized")
            await self.loaded_plugin.reconfigure(
                decode_value(frame.params.get("config"))
            )
            return None
        if frame.method == "invoke_tool":
            if self.loaded_plugin is None:
                raise InvalidRequest("Runner is not initialized")
            call = decode_value(frame.params.get("context"))
            args = decode_value(frame.params.get("args", {}))
            if not isinstance(args, Mapping):
                raise InvalidRequest("tool args must be an object")
            result = await self.loaded_plugin.invoke_tool(
                str(frame.params["handler_id"]),
                call,
                args,
            )
            return ResponseFrame(
                id=frame.id,
                result=encode_value(result),
                event_extra=call.event._state.extra_writes
                if call.event is not None
                else None,
            )
        if frame.method == "invoke_hook":
            if self.loaded_plugin is None:
                raise InvalidRequest("Runner is not initialized")
            event = decode_value(frame.params.get("event"))
            if event is not None and not isinstance(event, MessageEvent):
                raise InvalidRequest("hook event must be a MessageEvent or null")
            payload = decode_value(frame.params.get("payload", {}))
            if not isinstance(payload, Mapping):
                raise InvalidRequest("hook payload must be an object")
            result = await self.loaded_plugin.invoke_hook(
                str(frame.params["handler_id"]),
                event,
                payload,
            )
            return ResponseFrame(
                id=frame.id,
                result=encode_value(result),
                event_extra=event._state.extra_writes
                if event is not None and frame.params.get("stage") != "llm_chunk"
                else None,
            )
        if frame.method == "session_consider":
            event = decode_value(frame.params.get("event"))
            if not isinstance(event, MessageEvent):
                raise InvalidRequest("session_consider event must be a MessageEvent")
            return {"matches": self._session_service()._consider(event)}
        if frame.method == "session_matched":
            event = decode_value(frame.params.get("event"))
            if not isinstance(event, MessageEvent):
                raise InvalidRequest("session_matched event must be a MessageEvent")
            self._session_service()._deliver(str(frame.params["waiter_id"]), event)
            return None
        if frame.method == "session_timeout":
            self._session_service()._timeout(str(frame.params["waiter_id"]))
            return None
        if frame.method == "shutdown":
            await self._stop_plugin()
            self._closing = True
            return None
        raise InvalidRequest(f"unknown Runner method: {frame.method}")

    def _session_service(self) -> SessionService:
        """Return the loaded plugin's session service.

        Raises:
            InvalidRequest: The Runner or its session service is unavailable.
        """
        loaded = self.loaded_plugin
        if loaded is None:
            raise InvalidRequest("Runner is not initialized")
        sessions = loaded.instance.context.sessions
        if not isinstance(sessions, SessionService):
            raise InvalidRequest("session service is unavailable")
        return sessions

    async def _initialize(self, frame: RequestFrame) -> dict[str, Any]:
        """Load and start the plugin after protocol negotiation.

        Args:
            frame: Initialize request containing config and capability grants.

        Raises:
            InvalidRequest: Initialization is repeated or negotiation fails.
        """
        if self.loaded_plugin is not None or self._initializing:
            raise InvalidRequest("Runner is already initialized")
        self._initializing = True
        try:
            protocol_versions = frame.params.get("protocol_versions")
            if not isinstance(protocol_versions, list) or not any(
                type(version) is int and version == PROTOCOL_VERSION
                for version in protocol_versions
            ):
                raise InvalidRequest("no supported protocol version")

            check_sdk_version(__version__, frame.params.get("sdk_versions"))
            raw_grants = frame.params.get("capabilities", [])
            if not isinstance(raw_grants, list):
                raise InvalidRequest("capabilities must be a list")
            grants: list[CapabilityGrant] = []
            for item in raw_grants:
                if not isinstance(item, Mapping):
                    raise InvalidRequest("capability grant must be an object")
                scope = decode_value(item.get("scope", {}))
                if not isinstance(scope, Mapping):
                    raise InvalidRequest("capability scope must be an object")
                grants.append(CapabilityGrant(id=str(item["id"]), scope=scope))

            config = decode_value(frame.params.get("config"))
            loaded = load_plugin(
                self.plugin_root,
                data_dir=self._data_dir,
                astrbot_version=frame.params.get("astrbot_version"),
                config=config,
                granted_capabilities=CapabilitySet(grants),
                host_capability_invoker=self._invoke_host_capability,
                host_capability_stream_invoker=self._invoke_host_capability_stream,
            )
            await loaded.start()
            self.loaded_plugin = loaded

            handlers: list[dict[str, Any]] = []
            for registration in loaded.registrations:
                spec = registration.spec
                details: dict[str, Any] = {}
                if spec.kind is HandlerKind.COMMAND:
                    details = {
                        "path": spec.path,
                        "aliases": list(spec.aliases),
                        "message_types": [
                            message_type.value for message_type in spec.message_types
                        ],
                        "platforms": list(spec.platforms),
                        "roles": [role.value for role in spec.roles],
                        "params": _command_params_schema(registration),
                    }
                elif spec.kind.value.startswith("hook."):
                    details = {
                        "stage": spec.kind.value.removeprefix("hook."),
                    }
                    if spec.kind is HandlerKind.HOOK_LLM_CHUNK:
                        details["batching"] = spec.batching
                elif spec.kind is HandlerKind.TOOL:
                    details = {
                        "name": spec.tool_name,
                        "description": spec.description,
                        "params": [
                            {
                                "name": param.name,
                                "type": param.type,
                                "description": param.description,
                                "required": param.required,
                            }
                            for param in tool_params_schema(
                                registration.handler,
                                handler_label=f"handler {registration.id!r}",
                            )
                        ],
                    }
                elif spec.kind is HandlerKind.MESSAGE:
                    details = {
                        "message_types": [
                            message_type.value for message_type in spec.message_types
                        ],
                        "platforms": list(spec.platforms),
                        "roles": [role.value for role in spec.roles],
                        "regex": spec.regex,
                        "regex_flags": spec.regex_flags,
                    }
                elif spec.kind in (HandlerKind.BUTTON_ACTION, HandlerKind.UI_ACTION):
                    details = {"action_id": spec.action_id}
                handlers.append(
                    {
                        "id": registration.id,
                        "kind": spec.kind.value,
                        "description": spec.description,
                        "priority": spec.priority,
                        "details": details,
                    }
                )

            handshake_ctx = loaded.instance.context
            skills: tuple[SkillSpec, ...] = ()
            if (
                frame.params.get("remote") is True
                and "skill.provide" in handshake_ctx.capabilities
            ):
                sources: dict[tuple[str, str], str] = {}
                skills = await asyncio.to_thread(
                    scan_skills, self.plugin_root, loaded.metadata.name, sources=sources
                )
                loaded.skill_sources = sources
            return {
                "protocol_version": PROTOCOL_VERSION,
                "sdk_version": __version__,
                "plugin": {
                    "id": loaded.metadata.plugin_id,
                    "name": loaded.metadata.name,
                    "version": loaded.metadata.version,
                    "schema_version": loaded.metadata.schema_version,
                },
                "handlers": handlers,
                "skills": [asdict(skill) for skill in skills],
                "web_routes": [
                    {
                        "route": route.route,
                        "methods": list(route.methods),
                        "description": route.description,
                    }
                    for route in handshake_ctx.web.routes
                ],
                "capabilities": list(handshake_ctx.capabilities),
                **loaded._service_registry._manifest(),
            }
        finally:
            self._initializing = False

    async def _invoke_host_capability(
        self,
        capability_id: str,
        operation: str,
        payload: Mapping[str, Any],
    ) -> Any:
        """Invoke one authorized capability through the Host peer.

        Args:
            capability_id: Capability required by the SDK service operation.
            operation: Operation within the capability namespace.
            payload: Operation input DTOs.

        Returns:
            Decoded Host capability result.
        """
        result = await self._peer.request(
            "capability.invoke",
            {
                "capability": capability_id,
                "operation": operation,
                "input": encode_value(dict(payload)),
            },
        )
        return decode_value(result)

    async def _run_stream_invocation(
        self,
        frame: RequestFrame,
        acknowledgements: asyncio.Queue[int],
    ) -> None:
        """Stream web responses or plugin resources with backpressure.

        Every yielded item (response info and each body chunk) is
        acknowledged by the Host before the next is produced, so slow
        clients throttle the plugin's generator (SSE, large files).
        """
        try:
            if self.loaded_plugin is None:
                raise InvalidRequest("Runner is not initialized")
            if frame.params.get("views") is not None:
                views_params = frame.params["views"]
                if not isinstance(views_params, Mapping):
                    raise InvalidRequest("views params must be an object")
                operation = str(views_params.get("operation") or "")
                page = views_params.get("page")
                path = views_params.get("path")
                stream = self.loaded_plugin.invoke_views(
                    operation,
                    str(page) if page is not None else None,
                    str(path) if path is not None else None,
                    digests=views_params.get("digests") is True,
                )
            elif "skill" in frame.params:
                skill = frame.params["skill"]
                if (
                    not isinstance(skill, Mapping)
                    or not isinstance(skill.get("name"), str)
                    or not isinstance(skill.get("path"), str)
                ):
                    raise InvalidRequest("Skill read requires name and path")
                stream = self.loaded_plugin.invoke_skill(skill["name"], skill["path"])
            else:
                from ..web import WebRequestInfo

                request = decode_value(frame.params.get("request"))
                if not isinstance(request, WebRequestInfo):
                    raise InvalidRequest("web request must be a WebRequestInfo")
                stream = self.loaded_plugin.invoke_web(request)
            sequence = 0
            async with contextlib.aclosing(stream):
                async for item in stream:
                    sequence += 1
                    await self._send(
                        YieldFrame(
                            id=frame.id, sequence=sequence, result=encode_value(item)
                        )
                    )
                    if await acknowledgements.get() != sequence:
                        raise InvalidRequest(
                            "Stream acknowledgement sequence does not match"
                        )
            await self._send(ResponseFrame(id=frame.id, result=None))
        except asyncio.CancelledError:
            await self._send(
                ErrorFrame(
                    id=frame.id,
                    code="CANCELLED",
                    message="stream invocation was cancelled",
                ),
            )
            raise
        except Exception as exc:
            code = (
                exc.code if isinstance(exc, AstrBotSDKError) else "PLUGIN_RUNTIME_ERROR"
            )
            await self._send(ErrorFrame(id=frame.id, code=code, message=str(exc)))

    async def _run_invocation(
        self,
        frame: RequestFrame,
        acknowledgements: asyncio.Queue[int],
    ) -> None:
        """Invoke a handler and suspend after each yielded result.

        Args:
            frame: Invoke request.
            acknowledgements: Sequence acknowledgements from the Host.
        """
        try:
            if self.loaded_plugin is None:
                raise InvalidRequest("Runner is not initialized")
            handler_id = frame.params.get("handler_id")
            raw_args = frame.params.get("args", [])
            raw_kwargs = frame.params.get("kwargs", {})
            if not isinstance(handler_id, str) or not handler_id:
                raise InvalidRequest("handler_id must be a non-empty string")
            if not isinstance(raw_args, list) or not isinstance(raw_kwargs, Mapping):
                raise InvalidRequest("handler args or kwargs are invalid")

            args = [decode_value(value) for value in raw_args]
            event = next((arg for arg in args if isinstance(arg, MessageEvent)), None)
            kwargs = {
                str(key): decode_value(value) for key, value in raw_kwargs.items()
            }
            sequence = 0
            # Async generators may run arbitrary code after yielding. Only a
            # coroutine has already finished by the time its result is available.
            single = inspect.iscoroutinefunction(
                self.loaded_plugin.get_handler(handler_id).handler
            )
            # The loader must reset its ContextVar tokens in this task even
            # when the consumer stops or cancels while waiting for an ACK.
            stream = self.loaded_plugin.invoke(handler_id, *args, **kwargs)
            async with contextlib.aclosing(stream):
                async for result in stream:
                    sequence += 1
                    stopped = (
                        result is not None and result.propagation is Propagation.STOP
                    )
                    encoded = encode_result(result)
                    if single and not stopped:
                        try:
                            await self._send(
                                ResponseFrame(
                                    id=frame.id,
                                    result={"return": encoded},
                                    event_extra=event._state.extra_writes
                                    if event
                                    else None,
                                )
                            )
                        except _FrameTooLarge:
                            # The result and extras may fit separately. Deliver
                            # the existing value without invoking the plugin again.
                            pass
                        else:
                            return
                    await self._send(
                        YieldFrame(
                            id=frame.id,
                            sequence=sequence,
                            result=encoded,
                            event_extra=event._state.extra_writes
                            if stopped and event
                            else None,
                        )
                    )
                    if stopped:
                        return  # A stop yield is terminal and needs no acknowledgement.
                    acknowledged_sequence = await acknowledgements.get()
                    if acknowledged_sequence != sequence:
                        raise InvalidRequest(
                            "yield acknowledgement sequence does not match"
                        )
            await self._send(
                ResponseFrame(
                    id=frame.id,
                    event_extra=event._state.extra_writes
                    if event is not None
                    else None,
                )
            )
        except asyncio.CancelledError:
            await self._send(
                ErrorFrame(
                    id=frame.id,
                    code="CANCELLED",
                    message="handler invocation was cancelled",
                )
            )
            raise
        except Exception as exc:
            code = (
                exc.code if isinstance(exc, AstrBotSDKError) else "PLUGIN_RUNTIME_ERROR"
            )
            await self._send(ErrorFrame(id=frame.id, code=code, message=str(exc)))

    async def _invoke_host_capability_stream(
        self,
        capability_id: str,
        operation: str,
        payload: Mapping[str, Any],
    ) -> AsyncGenerator[Any, None]:
        """Call a Host capability as a flow-controlled stream.

        Requesting the next item acknowledges the previous one. Model chunks
        and Agent events can arrive within a bounded window after the first ACK.
        """
        replay = (capability_id, operation) == ("agent.run", "events")
        if replay:
            payload = {**payload, "batch_deltas": True}
        params = {
            "capability": capability_id,
            "operation": operation,
            "input": encode_value(payload),
        }
        if (capability_id, operation) in STREAM_WINDOWS:
            params["pipelined"] = True

        stream_id = f"runner-cap-stream:{uuid.uuid4().hex}"
        queue: asyncio.Queue[ProtocolFrame | Exception] = asyncio.Queue()
        self._capability_streams[stream_id] = queue
        completed = False
        sequence = 0
        try:
            await self._send(
                RequestFrame(
                    id=stream_id,
                    method="capability.invoke",
                    params=params,
                ),
            )
            while True:
                frame = await queue.get()
                if isinstance(frame, Exception):
                    raise frame
                if isinstance(frame, YieldFrame):
                    sequence += 1
                    if frame.sequence != sequence:
                        raise InvalidRequest(
                            "capability stream yield sequence does not match"
                        )
                    if replay and isinstance(frame.result, list):
                        # Acknowledge a batch only after its last event is consumed.
                        for event in frame.result:
                            yield decode_value(event)
                    else:
                        yield decode_value(frame.result)
                    await self._send(
                        AckFrame(id=stream_id, sequence=frame.sequence),
                    )
                elif isinstance(frame, ResponseFrame):
                    completed = True
                    return
                elif isinstance(frame, ErrorFrame):
                    completed = True
                    raise RemoteHostError(frame.code, frame.message)
                else:
                    raise InvalidRequest(
                        f"unexpected capability stream frame: {type(frame).__name__}"
                    )
        finally:
            self._capability_streams.pop(stream_id, None)
            if not completed:
                # The Host may be waiting for the next ACK or a provider chunk.
                # Cleanup must not leave the handler waiting on a broken link.
                with contextlib.suppress(HostUnavailable, TimeoutError):
                    async with asyncio.timeout(1):
                        await self._send(CancelFrame(id=stream_id))

    async def _stop_plugin(self) -> None:
        """Cancel active invocations and stop the loaded plugin."""
        if self.loaded_plugin is not None:
            # Unblock pending session waits before tasks are cancelled so a
            # waiting next() fails with HostUnavailable instead of hanging.
            with contextlib.suppress(Exception):
                self._session_service()._fail_all(
                    HostUnavailable("plugin Runner is shutting down")
                )
        current_task = asyncio.current_task()
        tasks = [
            task for task, _ in self._invocations.values() if task is not current_task
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._invocations.clear()
        if self.loaded_plugin is not None:
            with contextlib.suppress(Exception):
                await self.loaded_plugin.shutdown()
            self.loaded_plugin = None
