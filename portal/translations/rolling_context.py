"""Immutable source-window snapshots inherited by each segment's translation task."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

MAX_CONTEXT_CHARS = 1024
MAX_LOOKAHEAD_CHARS = 256


@dataclass(frozen=True, slots=True)
class SourceWindow:
    previous: str = ""
    lookahead: str = ""


source_window: ContextVar[SourceWindow | None] = ContextVar("translation_source_window", default=None)
