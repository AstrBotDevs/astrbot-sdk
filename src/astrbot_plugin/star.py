from __future__ import annotations

import logging

from .context import PluginContext


class Star[ConfigT]:
    """Base class for an AstrBot SDK plugin."""

    def __init__(self, context: PluginContext[ConfigT]) -> None:
        self.context = context

    @property
    def config(self) -> ConfigT:
        return self.context.config

    @property
    def logger(self) -> logging.Logger:
        return self.context.logger
