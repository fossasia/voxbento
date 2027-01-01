"""Per-segment metadata inherited by translation tasks, never by other rooms."""

from __future__ import annotations

import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal


@dataclass(frozen=True)
class SegmentTiming:
    source_received_at_ms: int
    sync_offset_ms: int


@dataclass(frozen=True)
class SegmentCounter:
    counter_id: str
    source_order_us: int


segment_timing: ContextVar[SegmentTiming | None] = ContextVar("segment_timing", default=None)
segment_counter: ContextVar[SegmentCounter | None] = ContextVar("segment_counter", default=None)
_last_source_order_us = 0


def new_segment_counter(kind: Literal["floor", "booth"], row_id: int, created_at: datetime) -> SegmentCounter:
    """Stamp a committed final once, before translation or speech can reorder its delivery."""
    # SQLite returns naive UTC and can reuse a deleted row's primary key.
    created = created_at.replace(tzinfo=UTC) if created_at.tzinfo is None else created_at.astimezone(UTC)
    name = f"urn:voxbento:caption-counter:{kind}:{row_id}:{created:%Y%m%d%H%M%S%f}"
    counter_id = str(uuid.uuid5(uuid.NAMESPACE_URL, name))

    # The single portal event loop never yields here, even for different source locks.
    # Keep publication order through clock collisions and backwards adjustments.
    global _last_source_order_us
    _last_source_order_us = max(time.time_ns() // 1_000, _last_source_order_us + 1)
    return SegmentCounter(counter_id, _last_source_order_us)


def timing_metadata() -> dict[str, int | str]:
    metadata: dict[str, int | str] = {}
    counter = segment_counter.get()
    if counter is not None:
        metadata.update(counter_id=counter.counter_id, source_order_us=counter.source_order_us)
    timing = segment_timing.get()
    if timing is not None:
        metadata.update(
            source_received_at_ms=timing.source_received_at_ms,
            timestamp_basis="stt_receive_wall_clock",
            sync_offset_ms=timing.sync_offset_ms,
            server_sent_at_ms=int(time.time() * 1000),
        )
    return metadata
