"""What each event uses: transcription, translation, AI voice and listening (#1166).

Services call ``record`` where the work happens. It only adds to an in-memory counter for
the current UTC hour; nothing on the live path touches the database. ``UsageMeter.flush``
adds the counters to ``usage_records`` in one transaction every ``FLUSH_INTERVAL_SECS``,
soon after a transcription worker stops, and at shutdown, so a crash loses at most one
interval while saves succeed. A failed save is logged once per outage (``portal.outage_log``)
and its counts are kept for the next save, up to ``MAX_PENDING_KEYS`` counters; a crash during
a database outage loses everything since the last save that worked.

What is counted:

- ``transcription``: seconds of booth audio read from ffmpeg for the provider, including audio
  it skips when it falls behind.
- ``translation``: characters of each segment the engine was asked to translate, once per
  target language. Segments skipped before the engine call (nobody listening, stale, queue
  full, model still downloading) are not counted; calls that fail are not either.
- ``speech``: seconds of AI voice made.
- ``listening`` and ``listeners``: seconds listeners were connected to a channel, and the
  connections they opened. ``ListeningSampler`` reads them every ``LISTENING_SAMPLE_SECS``:
  WHEP audio from the MediaMTX Control API (the portal never sees WHEP playback, which
  needs no token), and AI translation channels (translated captions, and AI voice where the room
  has it) from the portal's own ``/ws/tts`` sockets. Interpreter and
  Mission Control players add ``MONITOR_QUERY`` to their WHEP URL, so staff monitoring is
  not counted as listening. This is best effort: WHEP reads need no token, so the mark is
  not secret and a listener who adds it leaves out only their own listening.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import AsyncIterator, Callable, Container, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from portal.booth_identity import parse_booth_id
from portal.config import settings
from portal.database import get_session
from portal.globals import get_http_client
from portal.models import Event, Room, UsageRecord, utc_now
from portal.outage_log import OutageLog
from portal.websockets.manager import tts_manager

logger = logging.getLogger(__name__)

TRANSCRIPTION = "transcription"
TRANSLATION = "translation"
SPEECH = "speech"
LISTENING = "listening"
LISTENERS = "listeners"
UNITS = {
    TRANSCRIPTION: "seconds",
    TRANSLATION: "characters",
    SPEECH: "seconds",
    LISTENING: "seconds",
    LISTENERS: "connections",
}
# The "provider" of listening: how the audio reached the listener.
WEBRTC = "webrtc"
AI_TRANSLATION = "ai_translation"

FLUSH_INTERVAL_SECS = 60.0
# A stopped worker asks for a save; others stopping around the same time share it.
FLUSH_SOON_SECS = 2.0
# Distinct counters kept while the database is down. One room uses a few dozen per hour.
MAX_PENDING_KEYS = 20000
# The last save at shutdown has no next interval to fall back on, so it gets a few tries.
SHUTDOWN_FLUSH_ATTEMPTS = 3
SHUTDOWN_RETRY_DELAY_SECS = 0.5

LISTENING_SAMPLE_SECS = 15.0
# Added to a WHEP URL by staff players (booth page, Mission Control).
MONITOR_QUERY = "monitor=1"
MEDIAMTX_TIMEOUT_SECS = 3.0
MEDIAMTX_PAGE_SIZE = 1000
MEDIAMTX_MAX_PAGES = 50
# "{event_slug}/{room_id}/{language_code}", as built by booth_identity.make_mediamtx_path.
_CHANNEL_PATH = re.compile(r"(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)/(?P<room>\d+)/(?P<lang>[a-z]{2}|floor)")

# Column sizes in usage_records: a longer value must not fail the whole save.
_PROVIDER_LEN = 32
_MODEL_LEN = 100
_LANGUAGE_LEN = 10
# Largest id an Integer column holds; a room id from a URL can be bigger.
_MAX_ID = 2**31 - 1


def _hour(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


@dataclass(frozen=True)
class UsageKey:
    """One counter. Callers name the event by id or by slug, whichever they hold."""

    event_id: int | None
    event_slug: str | None
    room_id: int | None
    service: str
    provider: str
    model: str
    language_code: str
    period_start: datetime


@dataclass
class UsageMeter:
    clock: Callable[[], datetime] = utc_now
    _pending: dict[UsageKey, float] = field(default_factory=dict)
    # Made by ``run``, on the loop that waits on it.
    _wake: asyncio.Event | None = None
    # Held from taking a batch out of ``_pending`` until its save has ended.
    _saving: asyncio.Lock = field(default_factory=asyncio.Lock)
    _outage: OutageLog = field(default_factory=lambda: OutageLog(logger, "usage_flush_failed"))
    _full: OutageLog = field(default_factory=lambda: OutageLog(logger, "usage_counters_full"))
    _retry_batch: dict[UsageKey, float] = field(default_factory=dict)
    _drain_callbacks: list[Callable[[], None]] = field(default_factory=list)
    _pending_samplers: list[ListeningSampler] = field(default_factory=list)

    # ── Live path (synchronous, never touches the database) ───────────────────

    def record(
        self,
        service: str,
        amount: float,
        *,
        event_id: int | None = None,
        event_slug: str | None = None,
        room_id: int | None = None,
        provider: str = "",
        model: str = "",
        language_code: str = "",
        period_start: datetime | None = None,
    ) -> bool:
        if not math.isfinite(amount) or amount <= 0 or (event_id is None and not event_slug):
            return False
        if room_id is not None and not 0 < room_id <= _MAX_ID:
            return False  # not a room that can exist; saving it would fail every later save
        key = UsageKey(
            event_id=event_id,
            event_slug=None if event_id is not None else event_slug,
            room_id=room_id,
            service=service,
            provider=(provider or "")[:_PROVIDER_LEN],
            model=(model or "")[:_MODEL_LEN],
            language_code=(language_code or "")[:_LANGUAGE_LEN],
            period_start=_hour(period_start if period_start is not None else self.clock()),
        )
        if key not in self._pending and len(self._pending) >= MAX_PENDING_KEYS:
            self._full.failed()
            return False
        self._pending[key] = self._pending.get(key, 0.0) + amount
        return True

    def request_flush(self) -> None:
        """Save soon rather than at the next interval (a transcription worker stopped)."""
        if self._wake is not None:
            self._wake.set()

    def pending(self) -> dict[UsageKey, float]:
        """Counters not saved yet, for reports that must not lag a minute behind.

        Read it with the saved rows inside ``settled()``, or a batch being saved is in neither.
        """
        merged = dict(self._pending)
        for key, amount in self._retry_batch.items():
            merged[key] = merged.get(key, 0.0) + amount
        for sampler in self._pending_samplers:
            for (event_slug, room_id, provider, language_code, period), count in sampler._pending_listeners.items():
                key = UsageKey(
                    event_id=None,
                    event_slug=event_slug,
                    room_id=room_id,
                    service=LISTENERS,
                    provider=(provider or "")[:_PROVIDER_LEN],
                    model="",
                    language_code=(language_code or "")[:_LANGUAGE_LEN],
                    period_start=period,
                )
                merged[key] = merged.get(key, 0.0) + count
        return merged

    @asynccontextmanager
    async def settled(self) -> AsyncIterator[None]:
        """Hold off saves while a report reads the saved rows and ``pending()``.

        Waits for a save under way to end, so each count is in exactly one of the two.
        """
        async with self._saving:
            yield

    # ── Persistence (background) ──────────────────────────────────────────────

    async def flush(self) -> int:
        """Add the counters to the database. Returns how many rows were written."""
        async with self._saving:
            if not self._pending and not self._retry_batch:
                return 0
            # Swapped before the save awaits: counts recorded while it runs go to the next one.
            batch, self._pending = self._pending, {}
            if self._retry_batch:
                for key, amount in self._retry_batch.items():
                    batch[key] = batch.get(key, 0.0) + amount
                self._retry_batch = {}
            save = asyncio.ensure_future(save_usage(batch, self.clock()))
            try:
                written = await asyncio.shield(save)
            except asyncio.CancelledError:
                # Shutdown while a save runs: let it finish, as its commit may already be done.
                # Only a save that failed goes back for the shutdown save, so none is saved twice.
                await asyncio.gather(save, return_exceptions=True)
                if save.cancelled() or save.exception() is not None:
                    self._put_back(batch)
                raise
            except (SQLAlchemyError, OSError):
                self._outage.failed()
                logger.debug("Usage flush failed", exc_info=True)
                self._put_back(batch)
                return 0
        self._outage.recovered()
        self._full.recovered()
        return written

    def _put_back(self, batch: dict[UsageKey, float]) -> None:
        for key, amount in batch.items():
            if key in self._pending or len(self._pending) < MAX_PENDING_KEYS:
                self._pending[key] = self._pending.get(key, 0.0) + amount
            elif key in self._retry_batch or len(self._retry_batch) < MAX_PENDING_KEYS:
                self._retry_batch[key] = self._retry_batch.get(key, 0.0) + amount
            else:
                self._full.failed()

    async def run(self, interval: float = FLUSH_INTERVAL_SECS) -> None:
        self._wake = wake = asyncio.Event()
        try:
            while True:
                try:
                    await asyncio.wait_for(wake.wait(), timeout=interval)
                    await asyncio.sleep(FLUSH_SOON_SECS)
                except TimeoutError:
                    pass
                wake.clear()
                await self.flush()
        finally:
            for attempt in range(SHUTDOWN_FLUSH_ATTEMPTS):
                if attempt:
                    await asyncio.sleep(SHUTDOWN_RETRY_DELAY_SECS)
                await self.flush()
                for cb in self._drain_callbacks:
                    cb()
                if self._pending or self._retry_batch:
                    await self.flush()
                if not self._pending and not self._retry_batch and not any(
                    s._pending_listeners for s in self._pending_samplers
                ):
                    break
            else:
                unsaved_listeners = sum(len(s._pending_listeners) for s in self._pending_samplers)
                logger.warning(
                    "usage_shutdown_flush_failed unsaved=%d unsaved_listeners=%d",
                    len(self._pending) + len(self._retry_batch),
                    unsaved_listeners,
                )


async def save_usage(batch: dict[UsageKey, float], now: datetime) -> int:
    """Add each counter to its hourly row, in one transaction."""
    ids = {key.event_id for key in batch if key.event_id is not None}
    slugs = {key.event_slug for key in batch if key.event_slug}
    async with get_session() as session:
        # Only events that still exist: one deleted since must not fail the whole save on its foreign key.
        found = select(Event.id, Event.slug).where(or_(Event.id.in_(ids), Event.slug.in_(slugs)))
        events = (await session.execute(found)).all()
        existing = {event_id for event_id, _ in events}
        by_slug = {slug: event_id for event_id, slug in events}
        # A listener's AI translation URL names its room, which may be another event's or no room at all.
        # Only this event's rooms count; saved rows keep a room that is deleted later.
        room_ids = {key.room_id for key in batch if key.room_id is not None}
        room_events = (
            dict((await session.execute(select(Room.id, Room.event_id).where(Room.id.in_(room_ids)))).all())
            if room_ids
            else {}
        )

        rows: dict[tuple, float] = {}
        for key, amount in batch.items():
            event_id = key.event_id if key.event_id in existing else by_slug.get(key.event_slug)
            if event_id is None:
                continue  # the event was deleted; nothing to report under
            if key.room_id is not None and room_events.get(key.room_id) != event_id:
                continue
            row = (event_id, key.room_id, key.service, key.provider, key.model, key.language_code, key.period_start)
            rows[row] = rows.get(row, 0.0) + amount

        for (event_id, room_id, service, provider, model, language_code, period_start), amount in rows.items():
            changed = await session.execute(
                update(UsageRecord)
                .where(
                    UsageRecord.event_id == event_id,
                    UsageRecord.room_id.is_(None) if room_id is None else UsageRecord.room_id == room_id,
                    UsageRecord.service == service,
                    UsageRecord.provider == provider,
                    UsageRecord.model == model,
                    UsageRecord.language_code == language_code,
                    UsageRecord.period_start == period_start,
                )
                .values(quantity=UsageRecord.quantity + amount, updated_at=now)
            )
            if changed.rowcount == 0:
                session.add(
                    UsageRecord(
                        event_id=event_id,
                        room_id=room_id,
                        service=service,
                        provider=provider,
                        model=model,
                        language_code=language_code,
                        unit=UNITS.get(service, ""),
                        quantity=amount,
                        period_start=period_start,
                        updated_at=now,
                    )
                )
    return len(rows)


meter = UsageMeter()


def record(
    service: str,
    amount: float,
    *,
    event_id: int | None = None,
    event_slug: str | None = None,
    room_id: int | None = None,
    provider: str = "",
    model: str = "",
    language_code: str = "",
) -> None:
    """Count usage on the shared meter (see ``UsageMeter.record``)."""
    meter.record(
        service,
        amount,
        event_id=event_id,
        event_slug=event_slug,
        room_id=room_id,
        provider=provider,
        model=model,
        language_code=language_code,
    )


# ── Transcription audio ───────────────────────────────────────────────────────


class _MeteredStream:
    def __init__(self, stream: asyncio.StreamReader, bytes_per_second: int, on_audio: Callable[[float], None]):
        self._stream = stream
        self._bytes_per_second = bytes_per_second
        self._on_audio = on_audio

    def _count(self, size: int) -> None:
        if size:
            self._on_audio(size / self._bytes_per_second)

    async def read(self, n: int = -1) -> bytes:
        data = await self._stream.read(n)
        self._count(len(data))
        return data

    async def readexactly(self, n: int) -> bytes:
        try:
            data = await self._stream.readexactly(n)
        except asyncio.IncompleteReadError as exc:
            self._count(len(exc.partial))
            raise
        self._count(len(data))
        return data

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class MeteredProcess:
    """An ffmpeg process whose 16-bit mono PCM output is counted as seconds of audio.

    Providers read ``stdout`` and check ``returncode``; everything else is the process's own.
    """

    def __init__(self, process: asyncio.subprocess.Process, sample_rate: int, on_audio: Callable[[float], None]):
        self._process = process
        self._bytes_per_second = sample_rate * 2
        self._on_audio = on_audio
        self._stdout: _MeteredStream | None = None

    @property
    def stdout(self) -> _MeteredStream:
        # Wrapped on first use, so making the wrapper can never fail the worker.
        if self._stdout is None:
            self._stdout = _MeteredStream(self._process.stdout, self._bytes_per_second, self._on_audio)
        return self._stdout

    def __getattr__(self, name: str) -> Any:
        return getattr(self._process, name)


# ── Listening ─────────────────────────────────────────────────────────────────


def _parse_time(value: object) -> datetime | None:
    """MediaMTX times are RFC 3339 with up to nine fractional digits; Python reads six."""
    if not isinstance(value, str):
        return None
    text = re.sub(r"(\.\d{6})\d+", r"\1", value.strip())
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def is_monitor(query: str) -> bool:
    return "1" in parse_qs(query).get("monitor", [])


@dataclass(frozen=True)
class _Channel:
    event_slug: str | None
    room_id: int
    language_code: str
    provider: str


def listener_session(item: object) -> tuple[str, datetime, _Channel] | None:
    """A WHEP session from the MediaMTX list, if it is a listener playing a booth channel."""
    if not isinstance(item, dict) or item.get("state") != "read" or item.get("peerConnectionEstablished") is not True:
        return None
    query = item.get("query")
    if isinstance(query, str) and is_monitor(query):
        return None
    match = _CHANNEL_PATH.fullmatch(str(item.get("path") or ""))
    created = _parse_time(item.get("created"))
    session_id = item.get("id")
    if match is None or created is None or not isinstance(session_id, str) or not session_id:
        return None
    return session_id, created, _Channel(match["slug"], int(match["room"]), match["lang"], WEBRTC)


async def whep_sessions() -> list[object]:
    """Every WebRTC session MediaMTX has, across its pages."""
    items: list[object] = []
    page = 0
    while True:
        response = await get_http_client().get(
            f"{settings.mediamtx_api_base}/v3/webrtcsessions/list",
            params={"itemsPerPage": MEDIAMTX_PAGE_SIZE, "page": page},
            timeout=MEDIAMTX_TIMEOUT_SECS,
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            raise ValueError("Invalid MediaMTX session list")
        items.extend(body["items"])
        page += 1
        if page >= int(body.get("pageCount") or 0) or page >= MEDIAMTX_MAX_PAGES:
            return items


def voice_sessions(
    subscriptions: Iterable[tuple[object, int, str, str, datetime]],
) -> list[tuple[object, datetime, _Channel]]:
    """AI translation sockets as ``(socket, connected_at, channel)``."""
    sessions = []
    for ws, room_id, language_code, booth_id, connected_at in subscriptions:
        try:
            event_slug, _, _ = parse_booth_id(booth_id)
        except ValueError:
            event_slug = None
        sessions.append(
            (ws, connected_at, _Channel(event_slug, room_id, language_code.strip().lower(), AI_TRANSLATION))
        )
    return sessions


@dataclass
class ListeningSampler:
    """Adds listening time between samples to the meter.

    A session seen in two samples was connected the whole time between them, so it is
    credited for that gap even if a sample in between failed. A session's first sample
    credits it from when it connected, but never from before this sampler started, so a
    restart does not count time (or connections) the last run already saved. The time
    after a session's last successful sample is lost: at most one sample interval per
    connection, or longer if samples failed while it left.
    """

    meter: UsageMeter
    clock: Callable[[], datetime] = utc_now
    started_at: datetime = field(init=False)
    _webrtc: dict[object, datetime] = field(default_factory=dict)
    _voice: dict[object, datetime] = field(default_factory=dict)
    # WHEP sessions missing from the last sample.
    _missed: set[object] = field(default_factory=set)
    # Refused LISTENERS counts held for retry without retaining session/WebSocket objects.
    _pending_listeners: dict[tuple[str, int | None, str, str, datetime], int] = field(default_factory=dict)
    _retry_full: OutageLog = field(default_factory=lambda: OutageLog(logger, "usage_listener_retry_full"))
    _outage: OutageLog = field(default_factory=lambda: OutageLog(logger, "usage_listening_sample_failed"))

    def __post_init__(self) -> None:
        self.started_at = self.clock()
        self.meter._drain_callbacks.append(self._retry_pending_listeners)
        self.meter._pending_samplers.append(self)

    def _credit(
        self, credited: dict[object, datetime], sessions: Iterable[tuple[object, datetime, _Channel]], now: datetime
    ) -> dict[object, datetime]:
        seen: dict[object, datetime] = {}
        for ident, connected_at, channel in sessions:
            if ident in seen:
                continue  # listed twice: MediaMTX pages its list with separate requests
            where = {
                "event_slug": channel.event_slug,
                "room_id": channel.room_id,
                "provider": channel.provider,
                "language_code": channel.language_code,
            }
            since = credited.get(ident)
            if since is None:
                since = max(connected_at, self.started_at)
                if connected_at >= self.started_at:
                    period = _hour(now)
                    if (
                        not self.meter.record(LISTENERS, 1, period_start=period, **where)
                        and channel.event_slug
                        and (channel.room_id is None or 0 < channel.room_id <= _MAX_ID)
                    ):
                        retry_key = (
                            channel.event_slug,
                            channel.room_id,
                            channel.provider,
                            channel.language_code,
                            period,
                        )
                        if retry_key in self._pending_listeners or len(self._pending_listeners) < MAX_PENDING_KEYS:
                            self._pending_listeners[retry_key] = self._pending_listeners.get(retry_key, 0) + 1
                        else:
                            self._retry_full.failed()
            self.meter.record(LISTENING, (now - since).total_seconds(), **where)
            seen[ident] = max(since, now)
        return seen

    def _retry_pending_listeners(self) -> None:
        if not self._pending_listeners:
            return
        for retry_key, count in list(self._pending_listeners.items()):
            event_slug, room_id, provider, language_code, period = retry_key
            if self.meter.record(
                LISTENERS,
                count,
                event_slug=event_slug,
                room_id=room_id,
                provider=provider,
                language_code=language_code,
                period_start=period,
            ):
                del self._pending_listeners[retry_key]
        if len(self._pending_listeners) < MAX_PENDING_KEYS:
            self._retry_full.recovered()

    async def sample(self, voice_subscriptions: Iterable[tuple[object, int, str, str, datetime]] = ()) -> None:
        now = self.clock()
        self._retry_pending_listeners()
        self._voice = self._credit(self._voice, voice_sessions(voice_subscriptions), now)
        if not settings.mediamtx_api_base:
            return
        try:
            items = await whep_sessions()
        except (httpx.HTTPError, ValueError, TypeError):
            # Sessions keep their last sample: one still there next time was connected throughout.
            self._outage.failed()
            logger.debug("Listening sample failed", exc_info=True)
            return
        self._outage.recovered()
        now = self.clock()
        sessions = [session for item in items if (session := listener_session(item)) is not None]
        listed = self._credit(self._webrtc, sessions, now)
        # Pages are separate requests, so a session can slip past one sample when others leave. It keeps
        # its mark for one sample, or coming back would credit it from when it connected a second time.
        missed = {ident: since for ident, since in self._webrtc.items() if ident not in listed}
        self._webrtc = listed | {ident: since for ident, since in missed.items() if ident not in self._missed}
        self._missed = set(missed)

    async def run(self, interval: float = LISTENING_SAMPLE_SECS) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                await self.sample(tts_manager.subscriptions())
        finally:
            self._retry_pending_listeners()
            self._voice.clear()
            self._webrtc.clear()
            self._missed.clear()
            if not self._pending_listeners:
                if self._retry_pending_listeners in self.meter._drain_callbacks:
                    self.meter._drain_callbacks.remove(self._retry_pending_listeners)
                if self in self.meter._pending_samplers:
                    self.meter._pending_samplers.remove(self)


# ── Report ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class UsageLine:
    """Usage of one service on one UTC day (``day`` is None for a whole range)."""

    day: date | None
    room_id: int | None
    service: str
    provider: str
    model: str
    language_code: str
    quantity: float

    @property
    def unit(self) -> str:
        return UNITS.get(self.service, "")


_SERVICE_ORDER = {service: index for index, service in enumerate(UNITS)}


def _order(room_id: int | None, service: str, provider: str, model: str, language_code: str) -> tuple:
    # Rooms that no longer exist (no id) last; services in the order the page shows them.
    return (room_id is None, room_id or 0, _SERVICE_ORDER.get(service, 99), provider, model, language_code)


def lines_for_event(
    db_rows: Iterable[UsageRecord],
    pending: dict[UsageKey, float],
    *,
    event_id: int,
    event_slug: str,
    room_ids: Container[int],
    start: date | None = None,
    end: date | None = None,
) -> list[UsageLine]:
    """Saved rows plus the counters not saved yet, totalled per UTC day, within ``start``..``end``.

    A counter for a room not in ``room_ids`` (the event's rooms) is left out, as ``save_usage`` drops it.
    """
    totals: dict[tuple, float] = {}

    def add(period_start: datetime, room_id, service, provider, model, language_code, quantity) -> None:
        # SQLite drops the time zone; every stored time is UTC.
        day = (period_start.astimezone(timezone.utc) if period_start.tzinfo else period_start).date()
        if (start is not None and day < start) or (end is not None and day > end):
            return
        key = (day, room_id, service, provider, model, language_code)
        totals[key] = totals.get(key, 0.0) + quantity

    for row in db_rows:
        add(row.period_start, row.room_id, row.service, row.provider, row.model, row.language_code, row.quantity)
    for key, amount in pending.items():
        if key.room_id is not None and key.room_id not in room_ids:
            continue
        if key.event_id == event_id or (key.event_slug is not None and key.event_slug == event_slug):
            add(key.period_start, key.room_id, key.service, key.provider, key.model, key.language_code, amount)
    ordered = sorted(totals.items(), key=lambda item: (item[0][0], *_order(*item[0][1:])))
    return [UsageLine(*key, quantity) for key, quantity in ordered]


def whole_range(lines: Iterable[UsageLine]) -> list[UsageLine]:
    """The same usage, totalled over the whole range instead of per day."""
    totals: dict[tuple, float] = {}
    for line in lines:
        key = (line.room_id, line.service, line.provider, line.model, line.language_code)
        totals[key] = totals.get(key, 0.0) + line.quantity
    return [
        UsageLine(None, *key, quantity) for key, quantity in sorted(totals.items(), key=lambda item: _order(*item[0]))
    ]


def total_by_service(lines: Iterable[UsageLine]) -> dict[str, float]:
    totals = dict.fromkeys(UNITS, 0.0)
    for line in lines:
        totals[line.service] = totals.get(line.service, 0.0) + line.quantity
    return totals


def day_range(start: date | None, end: date | None) -> tuple[datetime | None, datetime | None]:
    """UTC bounds of the hours that make up ``start``..``end`` (inclusive days)."""
    lower = datetime(start.year, start.month, start.day, tzinfo=timezone.utc) if start else None
    # The last representable day has no next day to stop before; nothing comes after it anyway.
    upper = (
        datetime(end.year, end.month, end.day, tzinfo=timezone.utc) + timedelta(days=1)
        if end and end < date.max
        else None
    )
    return lower, upper
