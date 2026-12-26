from typing import Final

from .registration import on as _on

button_action: Final = _on.button_action
ui_action: Final = _on.ui_action
command: Final = _on.command
message: Final = _on.message
tool: Final = _on.tool

__all__ = ["button_action", "command", "message", "tool", "ui_action"]
