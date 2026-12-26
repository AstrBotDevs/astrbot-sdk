from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import importlib
import importlib.machinery
import inspect
import logging
import os
import sys
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from ..capabilities import DEFAULT_CAPABILITY_IDS, CapabilityGrant, CapabilitySet
from ..context import (
    HostCapabilityInvoker,
    HostCapabilityStreamInvoker,
    PluginContext,
    PluginInfo,
    PluginRuntimeKind,
)
from ..errors import (
    CapabilityDenied,
    InvalidHandlerResult,
    InvalidPluginDefinition,
    InvalidRequest,
    NotFound,
    PluginImportError,
)
from ..events import MessageEvent
from ..file_transfer import FileChunks
from ..lifecycle import ConfigChangedEvent, ShutdownEvent
from ..messages import to_message_chain
from ..plugin_service import PluginServiceRegistry
from ..registration import (
    HandlerKind,
    HandlerRegistration,
    discover_handlers,
)
from ..resources import MAX_FILE_BYTES, resource_chunks, resource_path
from ..results import EventResult, MessageResult, Propagation
from ..services import prepare_outbound_chain
from ..star import Star
from ..tools import ToolCallContext
from ..web import WebRequestInfo
from .metadata import PluginMetadata, load_metadata


def _default_data_dir(metadata: PluginMetadata) -> Path:
    """Resolve the Runner-local persistent directory for one plugin.

    Args:
        metadata: Loaded plugin metadata.

    Returns:
        Directory below ASTRBOT_SDK_DATA_DIR or the current working directory.
    """
    base = os.environ.get("ASTRBOT_SDK_DATA_DIR")
    root = Path(base) if base else Path.cwd() / "data" / "sdk-plugins"
    return root / metadata.plugin_id.replace("/", "_")


def _is_event_parameter(param: inspect.Parameter) -> bool:
    """Check whether one parameter is the MessageEvent injection slot."""
    annotation = param.annotation
    if annotation is MessageEvent:
        return True
    import types
    import typing

    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        if MessageEvent in typing.get_args(annotation):
            return True
    if isinstance(annotation, str):
        name = annotation.rsplit(".", 1)[-1].removesuffix(" | None")
        if name == "MessageEvent":
            return True
    return param.name == "event" and annotation is inspect.Parameter.empty


def _is_tool_context_param(param: inspect.Parameter) -> bool:
    """Check whether one parameter is the ToolCallContext injection slot."""
    annotation = param.annotation
    if annotation is ToolCallContext:
        return True
    if isinstance(annotation, str):
        return annotation.rsplit(".", 1)[-1] == "ToolCallContext"
    return param.name == "call" and annotation is inspect.Parameter.empty


def _plugin_namespace(plugin_root: Path) -> str:
    digest = hashlib.sha256(str(plugin_root.resolve()).encode()).hexdigest()[:16]
    return f"_astrbot_plugin_{digest}"


def _install_namespace(plugin_root: Path) -> str:
    namespace = _plugin_namespace(plugin_root)
    if namespace in sys.modules:
        return namespace

    init_file = plugin_root / "__init__.py"
    module = ModuleType(namespace)
    module.__path__ = [str(plugin_root)]  # type: ignore[attr-defined]
    module.__package__ = namespace
    module.__spec__ = importlib.machinery.ModuleSpec(
        namespace,
        loader=None,
        # Mirror a real package spec: frameworks that introspect importlib
        # metadata (e.g. Flask/Quart instance-path discovery) break on a
        # spec without origin and search locations.
        origin=str(init_file) if init_file.is_file() else "namespace",
        is_package=True,
    )
    module.__spec__.submodule_search_locations = [str(plugin_root)]
    sys.modules[namespace] = module
    return namespace


def _resolve_entrypoint(
    metadata: PluginMetadata,
    plugin_root: Path,
) -> type[Star[Any]]:
    namespace = _install_namespace(plugin_root)
    module_name = f"{namespace}.{metadata.runtime.module}"
    importlib.invalidate_caches()
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise PluginImportError(
            f"failed to import plugin module {metadata.runtime.module!r}: {exc}"
        ) from exc

    entrypoint: Any = module
    try:
        for attribute in metadata.runtime.plugin_class.split("."):
            entrypoint = getattr(entrypoint, attribute)
    except AttributeError as exc:
        raise PluginImportError(
            f"plugin entrypoint {metadata.runtime.entrypoint!r} was not found"
        ) from exc

    if not inspect.isclass(entrypoint) or not issubclass(entrypoint, Star):
        raise InvalidPluginDefinition(
            f"{metadata.runtime.entrypoint!r} must point to a Star subclass"
        )
    return entrypoint


def _filter_grants(
    metadata: PluginMetadata,
    grants: CapabilitySet,
) -> CapabilitySet:
    missing = metadata.capabilities.required_ids - DEFAULT_CAPABILITY_IDS - set(grants)
    if missing:
        capability_id = sorted(missing)[0]
        raise CapabilityDenied(f"required capability was not granted: {capability_id}")
    allowed = metadata.capabilities.all_ids | DEFAULT_CAPABILITY_IDS
    return CapabilitySet(
        [grant for grant in grants.values() if grant.id in allowed]
        + [
            CapabilityGrant(id=capability_id)
            for capability_id in sorted(DEFAULT_CAPABILITY_IDS.difference(grants))
        ]
    )


def _normalize_result(value: Any) -> EventResult | None:
    if value is None or isinstance(value, EventResult):
        return value
    if inspect.iscoroutine(value):
        value.close()
        raise InvalidHandlerResult(
            "handler returned a coroutine; await event.reply(...) for immediate "
            "delivery or return/yield event.chain_result(...) for the pipeline"
        )
    try:
        return MessageResult(message=to_message_chain(value))
    except (TypeError, ValueError) as exc:
        raise InvalidHandlerResult(
            f"handler returned unsupported value {type(value)!r}"
        ) from exc


@dataclass(slots=True)
class LoadedPlugin:
    metadata: PluginMetadata
    instance: Star[Any]
    registrations: tuple[HandlerRegistration, ...]
    plugin_root: Path = Path(".")
    _registrations_by_id: Mapping[str, HandlerRegistration] = field(
        init=False,
        repr=False,
    )
    _started: bool = field(default=False, init=False, repr=False)
    skill_sources: dict[tuple[str, str], str] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self._registrations_by_id = {
            registration.id: registration for registration in self.registrations
        }

    @property
    def _service_registry(self) -> PluginServiceRegistry:
        """Access lifecycle and dispatch operations reserved for the Runner."""
        registry = self.instance.context.service
        if not isinstance(registry, PluginServiceRegistry):
            raise InvalidRequest("plugin service registry is unavailable")
        return registry

    def get_handler(self, handler_id: str) -> HandlerRegistration:
        try:
            return self._registrations_by_id[handler_id]
        except KeyError as exc:
            raise NotFound(f"handler not found: {handler_id}") from exc

    async def invoke_web(
        self, request: WebRequestInfo
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Invoke one web route handler and stream the response.

        Yields the response info first, then body chunks, for the Host to
        replay as an HTTP response.
        """
        from ..web import WebRequest, normalize_web_result

        registration = next(
            (
                item
                for item in self.instance.context.web.routes
                if item.route == request.route
            ),
            None,
        )
        if registration is None:
            raise NotFound(f"web route not found: {request.route}")
        if request.method.upper() not in registration.methods:
            raise InvalidRequest(
                f"method {request.method} not allowed for {request.route}"
            )
        facade = WebRequest(request, self.instance.context)
        outcome = registration.handler(facade, **request.path_params)
        result = await outcome if inspect.isawaitable(outcome) else outcome
        info, chunks = await normalize_web_result(result)
        if isinstance(chunks, FileChunks) and await chunks.handoff(request.file_ticket):
            yield {"info": info, "local_file": True}
            return
        yield {"info": info}
        async for chunk in chunks:
            yield {"chunk": chunk}

    async def invoke_skill(
        self, name: str, path: str
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Stream a file advertised in this connection's Skill manifest.

        Args:
            name: Exact Skill name from initialization.
            path: Relative file path from the same Skill.

        Yields:
            Response metadata followed by file chunks.
        """
        source = self.skill_sources.get((name, path))
        if source is None:
            raise NotFound("Undeclared Skill file")
        target = await asyncio.to_thread(resource_path, self.plugin_root, source)
        size = target.stat().st_size
        if size > MAX_FILE_BYTES:
            raise InvalidRequest("Skill file exceeds 32 MiB")
        yield {"info": {"content_type": "application/octet-stream", "size": size}}
        async with aclosing(resource_chunks(self.plugin_root, source, size)) as chunks:
            async for chunk in chunks:
                yield {"chunk": chunk}

    async def invoke_views(
        self,
        operation: str,
        page: str | None = None,
        path: str | None = None,
        *,
        digests: bool = False,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Serve View metadata or stream one declared file."""
        from ..views import read_icon, read_view_file, view_manifest

        plugin_root = self.plugin_root
        if operation == "manifest":
            info = await asyncio.to_thread(
                view_manifest, plugin_root, self.metadata.pages, digests
            )
            yield {"info": info}
            return
        if operation == "icon":
            icon = next(
                (
                    view.get("icon")
                    for view in self.metadata.pages
                    if view.get("name") == page
                ),
                None,
            )
            if not isinstance(icon, str) or not icon or icon != path:
                raise InvalidRequest("Undeclared view icon")
            yield {"chunk": await asyncio.to_thread(read_icon, plugin_root, icon)}
            return
        if operation == "read":
            if not page or not path:
                raise InvalidRequest("views.read requires page and path")
            info, chunks = await read_view_file(plugin_root, page, path)
            async with aclosing(chunks):
                yield {"info": info}
                async for chunk in chunks:
                    yield {"chunk": chunk}
            return
        raise NotFound(f"unknown views operation: {operation}")

    async def _invoke_lifecycle(
        self,
        kind: HandlerKind,
        event: object | None = None,
    ) -> None:
        registration = next(
            (item for item in self.registrations if item.spec.kind is kind),
            None,
        )
        if registration is None:
            return

        parameters = inspect.signature(registration.handler).parameters
        if event is None:
            outcome = registration.handler()
        elif len(parameters) == 0:
            outcome = registration.handler()
        else:
            outcome = registration.handler(event)
        if inspect.isasyncgen(outcome):
            await outcome.aclose()
            raise InvalidHandlerResult(f"{kind.value} lifecycle handler cannot yield")
        result = await outcome
        if result is not None:
            raise InvalidHandlerResult(
                f"{kind.value} lifecycle handler must return None"
            )

    async def start(self) -> None:
        if self._started:
            return
        service = self._service_registry
        service._starting = True
        try:
            await self._invoke_lifecycle(HandlerKind.LIFECYCLE_STARTUP)
        finally:
            service._starting = False
        self._started = True

    async def reconfigure(self, config: Any) -> None:
        previous = self.instance.context.config
        self.instance.context.config = config
        await self._invoke_lifecycle(
            HandlerKind.LIFECYCLE_CONFIG_CHANGED,
            ConfigChangedEvent(previous=previous, current=config),
        )

    async def shutdown(self, *, deadline: datetime | None = None) -> None:
        if not self._started:
            return
        try:
            await self._invoke_lifecycle(
                HandlerKind.LIFECYCLE_SHUTDOWN,
                ShutdownEvent(deadline=deadline),
            )
        finally:
            self._started = False

    async def invoke_tool(
        self,
        handler_id: str,
        call: ToolCallContext,
        args: Mapping[str, Any],
    ) -> Any:
        """Invoke one tool handler and return its JSON-safe result.

        Args:
            handler_id: Registered tool handler ID.
            call: Tool call context for injection.
            args: Tool arguments supplied by the LLM.

        Returns:
            Handler return value (str, JSON value, or None).

        Raises:
            InvalidHandlerResult: The handler yields or returns an awaitable
                instead of a plain value.
        """
        handler: Callable[..., Any] | None = self.instance.context.dynamic_tools.get(
            handler_id,
        )
        if handler is None:
            registration = self.get_handler(handler_id)
            if registration.spec.kind is not HandlerKind.TOOL:
                raise InvalidPluginDefinition(
                    f"handler {handler_id!r} is not a tool handler"
                )
            handler = registration.handler

        umo = call.umo or (call.event.umo if call.event is not None else None)
        token = (
            self.instance.context._bind_ambient_umo(umo) if umo is not None else None
        )
        event_token = (
            self.instance.context._bind_ambient_event(call.event)
            if call.event is not None
            else None
        )
        try:
            signature = inspect.signature(handler)
            parameters = list(signature.parameters.values())
            kwargs = dict(args)
            if parameters and _is_tool_context_param(parameters[0]):
                # Attach the live plugin context; it never crosses the protocol.
                call = dataclasses.replace(call, ctx=self.instance.context)
                outcome = handler(call, **kwargs)
            else:
                outcome = handler(**kwargs)

            if inspect.isasyncgen(outcome):
                await outcome.aclose()
                raise InvalidHandlerResult("tool handler cannot yield results")
            if not inspect.isawaitable(outcome):
                raise InvalidHandlerResult(
                    f"tool handler {handler_id!r} did not return an awaitable"
                )
            return await outcome
        finally:
            if token is not None:
                self.instance.context._reset_ambient_umo(token)
            if event_token is not None:
                self.instance.context._reset_ambient_event(event_token)

    async def invoke_hook(
        self,
        handler_id: str,
        event: MessageEvent | None,
        stage_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Invoke one Pipeline hook handler.

        A streaming observer receives one callback per chunk within the same
        event scope. Other hooks receive one stage snapshot.

        Args:
            handler_id: Registered hook handler ID.
            event: Triggering event, or None for plugin-initiated calls.
            stage_payload: Snapshot fields of the stage DTO.

        Returns:
            Write operations to apply after successful execution.
        """
        from ..hooks import HookDTO, LLMRequest, build_stage_dto
        from ..llm import ChatChunk
        from ..registration import _HOOK_KINDS

        registration = self.get_handler(handler_id)
        kind = registration.spec.kind
        if kind not in _HOOK_KINDS:
            raise InvalidPluginDefinition(
                f"handler {handler_id!r} is not a hook handler"
            )
        stage = kind.value.removeprefix("hook.")
        ctx = self.instance.context
        parameters = list(inspect.signature(registration.handler).parameters.values())
        args = (event,) if parameters and _is_event_parameter(parameters[0]) else ()
        takes_dto = len(parameters) > len(args)

        async def invoke(value: Any) -> None:
            call_args = (*args, value) if takes_dto and value is not None else args
            outcome = registration.handler(*call_args)
            if inspect.isasyncgen(outcome):
                await outcome.aclose()
                raise InvalidHandlerResult("hook handler cannot yield results")
            if not inspect.isawaitable(outcome):
                raise InvalidHandlerResult(
                    f"hook handler {handler_id!r} did not return an awaitable"
                )
            result = await outcome
            if result is not None:
                raise InvalidHandlerResult(
                    f"hook handler {handler_id!r} must return None"
                )

        dto = None
        umo_token = ctx._bind_ambient_umo(event.umo if event is not None else None)
        event_token = ctx._bind_ambient_event(event)
        try:
            if kind is HandlerKind.HOOK_LLM_CHUNK:
                stream_id = stage_payload.get("stream_id")
                if not isinstance(stream_id, str) or not stream_id:
                    raise InvalidRequest("llm_chunk requires a stream ID")
                stream = ctx._invoke_capability_stream(
                    "llm.observe", "stream_chunks", {"stream_id": stream_id}
                )
                async with aclosing(stream):
                    async for chunk in stream:
                        if not isinstance(chunk, ChatChunk):
                            raise InvalidRequest("expected a ChatChunk from the Host")
                        await invoke(chunk)
            else:
                dto = build_stage_dto(stage, stage_payload, context=ctx)
                await invoke(dto)
        finally:
            ctx._reset_ambient_event(event_token)
            ctx._reset_ambient_umo(umo_token)
            if isinstance(dto, LLMRequest):
                await dto._close()

        writes = dto._write_ops() if isinstance(dto, (HookDTO, LLMRequest)) else []
        return {"writes": writes}

    async def _prepare_result(self, result: EventResult | None) -> EventResult | None:
        # Upload local media sources so outbound chains only carry asset
        # references or public URLs across the protocol.
        if isinstance(result, MessageResult):
            ctx = self.instance.context
            event = ctx._ambient_event()
            prepared = await prepare_outbound_chain(
                result.message,
                ctx.assets,
                lifetime="event"
                if event and event._state.source_token
                else "persistent",
            )
            if prepared is not result.message:
                return MessageResult(
                    propagation=result.propagation,
                    message=prepared,
                    quote=result.quote,
                )
        return result

    async def invoke(
        self,
        handler_id: str,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncGenerator[EventResult | None, None]:
        registration = self.get_handler(handler_id)
        if registration.spec.kind.value.startswith("lifecycle."):
            raise InvalidPluginDefinition(
                "lifecycle handlers cannot be invoked as event handlers"
            )

        # Bind the triggering session so LLM provider selection defaults to
        # the provider this session selected.
        event = next(
            (arg for arg in args if isinstance(arg, MessageEvent)),
            None,
        )
        # The Host always sends the triggering event for ambient context.
        signature = registration.spec._command_signature
        if (
            signature is not None
            and signature.event is None
            and args
            and isinstance(args[0], MessageEvent)
        ):
            args = args[1:]
        umo = event.umo if event is not None else None
        token = (
            self.instance.context._bind_ambient_umo(umo) if umo is not None else None
        )
        event_token = (
            self.instance.context._bind_ambient_event(event)
            if event is not None
            else None
        )
        try:
            outcome = registration.handler(*args, **kwargs)
            if inspect.isasyncgen(outcome):
                try:
                    async for value in outcome:
                        result = _normalize_result(value)
                        if (
                            result is not None
                            and result.propagation is Propagation.STOP
                        ):
                            await outcome.aclose()
                            yield await self._prepare_result(result)
                            return
                        yield await self._prepare_result(result)
                finally:
                    await outcome.aclose()
                return

            if not inspect.isawaitable(outcome):
                raise InvalidHandlerResult(
                    f"handler {handler_id!r} did not return an awaitable"
                )
            yield await self._prepare_result(_normalize_result(await outcome))
        finally:
            if token is not None:
                self.instance.context._reset_ambient_umo(token)
            if event_token is not None:
                self.instance.context._reset_ambient_event(event_token)


def load_plugin(
    plugin_root: str | Path,
    *,
    config: Any = None,
    granted_capabilities: CapabilitySet | None = None,
    runtime_kind: PluginRuntimeKind = PluginRuntimeKind.SDK,
    logger: logging.Logger | None = None,
    host_capability_invoker: HostCapabilityInvoker | None = None,
    host_capability_stream_invoker: HostCapabilityStreamInvoker | None = None,
    data_dir: str | Path | None = None,
    astrbot_version: str | None = None,
) -> LoadedPlugin:
    root = Path(plugin_root).resolve()
    metadata = load_metadata(root)
    logger = logger or logging.getLogger(f"astrbot.plugin.{metadata.name}")

    grants = _filter_grants(
        metadata,
        granted_capabilities or CapabilitySet(),
    )
    plugin_data_dir = (
        Path(data_dir)
        if data_dir is not None
        else _default_data_dir(
            metadata,
        )
    )
    plugin_data_dir.mkdir(parents=True, exist_ok=True)
    context = PluginContext(
        plugin=PluginInfo(
            id=metadata.plugin_id,
            name=metadata.name,
            version=metadata.version,
            runtime_kind=runtime_kind,
        ),
        config=config,
        logger=logger,
        capabilities=grants,
        data_dir=plugin_data_dir,
        astrbot_version=astrbot_version,
        _host_capability_invoker=host_capability_invoker,
        _host_capability_stream_invoker=host_capability_stream_invoker,
    )

    plugin_class = _resolve_entrypoint(metadata, root)
    try:
        instance = plugin_class(context)
    except TypeError as exc:
        raise InvalidPluginDefinition(
            f"{metadata.runtime.entrypoint!r} must accept only PluginContext"
        ) from exc

    registrations = discover_handlers(instance)
    enabled: list[HandlerRegistration] = []
    for registration in registrations:
        capability_id = registration.spec.required_capability
        if capability_id is None:
            enabled.append(registration)
            continue
        if capability_id not in metadata.capabilities.all_ids:
            raise InvalidPluginDefinition(
                f"handler {registration.id!r} requires undeclared capability "
                f"{capability_id!r}"
            )
        if grants.has(capability_id):
            enabled.append(registration)

    return LoadedPlugin(
        metadata=metadata,
        instance=instance,
        registrations=tuple(enabled),
        plugin_root=root,
    )
