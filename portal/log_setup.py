"""Logging for the portal process (#1703).

Without this the root logger had no handler, so every ``portal.*`` INFO message was dropped and
warnings went through Python's last-resort handler without a time, level or logger name.

Only the ``portal`` logger follows ``LOG_LEVEL``; every ``portal.*`` module logger inherits it.
The root logger is set to WARNING, so other libraries print only warnings and errors: at INFO,
httpx logs every request with its full URL and faster-whisper logs every audio chunk.
"""

from __future__ import annotations

import logging

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(level: str) -> None:
    """Set the portal's level and, unless logging is already set up, add one formatted handler.

    If the root logger already has a handler (ours from an earlier call, or one the host set up
    before importing the app), the root logger is left as it is, so no record prints twice.

    uvicorn's own loggers keep their handlers and do not propagate, so access lines and their
    redaction filters are unchanged.
    """
    logging.getLogger("portal").setLevel(level)
    root = logging.getLogger()
    if root.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    root.addHandler(handler)
    root.setLevel(logging.WARNING)
