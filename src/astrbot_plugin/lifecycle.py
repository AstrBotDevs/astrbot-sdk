from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from .registration import HandlerKind, _lifecycle


@dataclass(frozen=True, slots=True)
class ConfigChangedEvent[ConfigT]:
    previous: ConfigT
    current: ConfigT


@dataclass(frozen=True, slots=True)
class ShutdownEvent:
    deadline: datetime | None = None


startup: Final = _lifecycle(HandlerKind.LIFECYCLE_STARTUP)
config_changed: Final = _lifecycle(HandlerKind.LIFECYCLE_CONFIG_CHANGED)
shutdown: Final = _lifecycle(HandlerKind.LIFECYCLE_SHUTDOWN)

__all__ = [
    "ConfigChangedEvent",
    "ShutdownEvent",
    "config_changed",
    "shutdown",
    "startup",
]
