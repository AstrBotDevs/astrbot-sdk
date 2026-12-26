from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypedDict

from .errors import NotFound
from .events import UMO
from .protocol_registry import JSONValue, register_protocol_dataclass

if TYPE_CHECKING:
    from .context import PluginContext

_READ_CAPABILITY = "persona.read"


@register_protocol_dataclass
@dataclass(frozen=True, slots=True)
class Persona:
    """A stored Core persona. For tools and skills, None means all and [] none."""

    persona_id: str
    system_prompt: str
    created_at: datetime
    updated_at: datetime
    id: int | None = None
    begin_dialogs: list[str] | None = None
    tools: list[str | dict[str, JSONValue]] | None = None
    skills: list[str | dict[str, JSONValue]] | None = None
    custom_error_message: str | None = None
    folder_id: str | None = None
    sort_order: int = 0


class Personality(TypedDict):
    """Public fields of the personality selected by Core for a session."""

    name: str
    prompt: str
    begin_dialogs: list[str]
    mood_imitation_dialogs: list[str]
    tools: list[str | dict[str, JSONValue]] | None
    skills: list[str | dict[str, JSONValue]] | None
    custom_error_message: str | None


class PersonaService:
    """Read stored personas and resolve the effective session persona."""

    def __init__(self, ctx: PluginContext[Any]) -> None:
        self._ctx = ctx

    async def get_persona(self, persona_id: str) -> Persona:
        """Look up a stored persona.

        Args:
            persona_id: The persona's string identifier.

        Returns:
            The stored persona snapshot.

        Raises:
            ValueError: The persona does not exist.
        """
        try:
            return await self._ctx._invoke_capability(
                _READ_CAPABILITY, "get_persona", {"persona_id": persona_id}
            )
        except NotFound as exc:
            raise ValueError(str(exc)) from exc

    async def get_all_personas(self) -> list[Persona]:
        """Return all stored persona snapshots in Core's order."""
        return await self._ctx._invoke_capability(
            _READ_CAPABILITY, "get_all_personas", {}
        )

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
        event = self._ctx._ambient_event()
        payload = {"umo": umo, "platform_name": platform_name}
        if event and event._state.source_token and str(umo) == str(event.umo):
            payload["source_token"] = event._state.source_token
        persona_id, persona, webchat_default = await self._ctx._invoke_capability(
            _READ_CAPABILITY, "resolve_selected_persona", payload
        )
        return persona_id, persona, webchat_default
