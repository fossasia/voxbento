"""Logging for the portal process (#1703).

Without this the root logger had no handler, so every ``portal.*`` INFO message was dropped and
warnings went through Python's last-resort handler without a time, level or logger name.

Only the ``portal`` logger follows ``LOG_LEVEL``; every ``portal.*`` module logger inherits it.
The root logger stays at WARNING, so other libraries log exactly as before: at INFO, httpx logs
every request with its full URL and faster-whisper logs every audio chunk.
"""

from __future__ import annotations

import logging

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(level: str) -> None:
    """Give the root logger one formatted handler and set the portal's level. Safe to call more than once.

    uvicorn's own loggers keep their handlers and do not propagate, so access lines and their
    redaction filters are unchanged.
    """
    root = logging.getLogger()
    if not any(getattr(handler, "_voxbento", False) for handler in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        handler._voxbento = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    logging.getLogger("portal").setLevel(level)
