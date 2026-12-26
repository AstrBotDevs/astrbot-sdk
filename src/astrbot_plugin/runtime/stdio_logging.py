"""Relay SDK plugin records over stderr alongside ordinary process diagnostics."""

from __future__ import annotations

import json
import logging

_MARKER = b"\x1eastrbot-log-v1 "


class _PluginFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Keep formatted arguments, multiline messages and tracebacks on one line.
        return _MARKER.decode() + json.dumps(
            [
                record.name,
                record.levelno,
                record.pathname,
                record.lineno,
                super().format(record),
            ]
        )


def configure_plugin_logging() -> None:
    """Install one stderr handler for all plugins in this stdio process."""
    logger = logging.getLogger("astrbot.plugin")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = logging.StreamHandler()
    handler.setFormatter(_PluginFormatter())
    logger.addHandler(handler)


def forward_stderr(logger: logging.Logger, line: bytes) -> None:
    """Restore plugin records on the Host logger and keep raw diagnostics at DEBUG."""
    # A print without a trailing newline may precede the next SDK record.
    raw, marker, payload = line.rpartition(_MARKER)
    record = None
    if marker:
        try:
            fields = json.loads(payload)
        except (ValueError, RecursionError):
            fields = None
        match fields:
            case [str(name), int(level), str(path), int(lineno), str(message)] if (
                name.startswith("astrbot.plugin.")
                and logging.DEBUG <= level <= logging.CRITICAL
            ):
                if logger.isEnabledFor(level):
                    record = logger.makeRecord(
                        name, level, path, lineno, message, (), None
                    )
                line = raw
    if line and logger.isEnabledFor(logging.DEBUG):
        if text := line.decode(errors="replace").rstrip():
            logger.debug("Plugin Runner stderr: %s", text)
    if record is not None:
        logger.handle(record)
