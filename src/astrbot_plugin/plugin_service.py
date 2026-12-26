from __future__ import annotations

import inspect
import math
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from .errors import CapabilityDenied, InvalidRequest
from .service_contract import component_requirements, declared_service_id

if TYPE_CHECKING:
    from .context import PluginContext


class _Handle:
    def __init__(self, ctx: PluginContext[Any], descriptor: dict[str, Any]) -> None:
        self._ctx = ctx
        self._descriptor = descriptor

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name not in self._descriptor["methods"]:
            raise AttributeError(name)

        async def call(*args: Any, **kwargs: Any) -> Any:
            return await self._ctx._invoke_capability(
                "service.call",
                "call",
                {
                    "generation": self._descriptor["generation"],
                    "plugin_id": self._descriptor["plugin_id"],
                    "service_id": self._descriptor["service_id"],
                    "method": name,
                    "args": list(args),
                    "kwargs": kwargs,
                },
            )

        return call


class PluginServiceRegistry:
    """Expose async contracts across the Runner boundary using SDK values."""

    def __init__(self, ctx: PluginContext[Any]) -> None:
        self._ctx = ctx
        self._starting = False
        self._services: dict[str, dict[str, Any]] = {}
        self._components: list[Any] = []

    def provide(self, *registrations: tuple[type, object]) -> None:
        """Stage contracts during startup for atomic publication by the Host."""
        if not self._starting:
            raise RuntimeError("Provide services during startup")
        if not self._ctx.capabilities.has("service.provide"):
            raise CapabilityDenied("service.provide was not granted")
        pending = {}
        for contract, impl in registrations:
            key = declared_service_id(contract)
            if key in pending or key in self._services:
                raise RuntimeError(f"Duplicate service: {key}")
            methods = {}
            for name, declaration in vars(contract).items():
                if name.startswith("_"):
                    continue
                method = getattr(impl, name, None)
                if (
                    not inspect.iscoroutinefunction(method)
                    or getattr(method, "__func__", method) is declaration
                ):
                    raise ValueError(f"Missing async implementation of {key}.{name}")
                methods[name] = method
            pending[key] = methods
        self._services.update(pending)

    def attach(self, component: object) -> None:
        """Subscribe a component to availability changes during startup."""
        if not self._starting:
            raise RuntimeError("Attach components during startup")
        if not self._ctx.capabilities.has("service.call"):
            raise CapabilityDenied("service.call was not granted")
        if not component_requirements(type(component)):
            raise ValueError("Missing @requires_services declaration")
        for hook in ("on_services_ready", "on_services_lost"):
            callback = getattr(component, hook, None)
            if callback is not None and not inspect.iscoroutinefunction(callback):
                raise ValueError(f"{hook} must be async")
        if not any(component is item for item in self._components):
            self._components.append(component)

    async def require(
        self,
        plugin_id: str,
        service_id: str,
        *,
        timeout: float = 5,  # noqa: ASYNC109
    ) -> Any:
        """Acquire a handle valid until the provider stops or restarts."""
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Service timeout must be a finite, nonnegative number")
        descriptor = await self._ctx._invoke_capability(
            "service.call",
            "require",
            {
                "plugin_id": plugin_id,
                "service_id": service_id,
                "timeout": timeout,
            },
        )
        return _Handle(self._ctx, descriptor)

    async def probe(self, plugin_id: str, service_id: str) -> bool:
        """Check availability without waiting for a provider to start."""
        return await self._ctx._invoke_capability(
            "service.call",
            "probe",
            {
                "plugin_id": plugin_id,
                "service_id": service_id,
            },
        )

    def _manifest(self) -> dict[str, Any]:
        return {
            "services": {key: list(methods) for key, methods in self._services.items()},
            "components": [
                [asdict(r) for r in component_requirements(type(item))]
                for item in self._components
            ],
        }

    async def _dispatch(self, params: dict[str, Any]) -> Any:
        if "component" in params:
            item = self._components[params["component"]]
            handles = params["handles"]
            for req in component_requirements(type(item)):
                if handles is None:
                    if hasattr(item, req.field):
                        delattr(item, req.field)
                else:
                    setattr(item, req.field, _Handle(self._ctx, handles[req.field]))
            hook = getattr(
                item,
                "on_services_lost" if handles is None else "on_services_ready",
                None,
            )
            if hook:
                await hook()
            return None
        method = self._services.get(params["service_id"], {}).get(params["method"])
        if method is None:
            raise InvalidRequest("Unknown service method")
        return await method(*params["args"], **params["kwargs"])
