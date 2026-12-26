from __future__ import annotations

type JSONValue = (
    None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]
)


_PROTOCOL_DATACLASSES: dict[str, type] = {}


def register_protocol_dataclass[T](cls: type[T]) -> type[T]:
    """Register one frozen dataclass for generic protocol serialization.

    The wire format uses the class name, so registered names are part of the
    protocol contract and must stay stable.
    """
    _PROTOCOL_DATACLASSES[cls.__name__] = cls
    return cls
