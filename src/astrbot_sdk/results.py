from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .messages import MessageChain


class Propagation(StrEnum):
    CONTINUE = "continue"
    STOP = "stop"


@dataclass(frozen=True, slots=True)
class EventResult:
    propagation: Propagation = Propagation.CONTINUE


@dataclass(frozen=True, slots=True)
class MessageResult(EventResult):
    message: MessageChain = MessageChain()
    quote: bool = False
