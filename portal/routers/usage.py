"""Usage page and CSV export for event owners and Admins (#1166)."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select

from portal import usage
from portal.attendance import format_duration
from portal.auth import get_access_flags, require_event_owner
from portal.database import get_session, list_rooms_for_event
from portal.models import Event, UsageRecord
from portal.room_setup import language_name
from portal.routers.admin import templates
from portal.routers.attendance import _csv_text
from portal.utils import reject_unstorable_path_ids

router = APIRouter(dependencies=[Depends(reject_unstorable_path_ids)])

SERVICE_LABELS = {
    usage.TRANSCRIPTION: "Transcription",
    usage.TRANSLATION: "Translation",
    usage.SPEECH: "AI voice",
    usage.LISTENING: "Listening",
    usage.LISTENERS: "Listener connections",
}
# The summary names translation by what it counts.
SUMMARY_LABELS = {**SERVICE_LABELS, usage.TRANSLATION: "Characters translated"}
LISTENING_LABELS = {usage.WEBRTC: "Audio stream", usage.AI_TRANSLATION: "AI translation"}


def _format(quantity: float, unit: str) -> str:
    return format_duration(quantity) if unit == "seconds" else f"{round(quantity):,}"


def _summary(lines: list[usage.UsageLine]) -> list[tuple[str, str]]:
    totals = usage.total_by_service(lines)
    return [(_format(totals[service], usage.UNITS[service]), label) for service, label in SUMMARY_LABELS.items()]


def _provider(line: usage.UsageLine) -> str:
    if line.service in (usage.LISTENING, usage.LISTENERS):
        return LISTENING_LABELS.get(line.provider, line.provider)
    return line.provider


def _language(code: str) -> str:
    return "Floor" if code == "floor" else language_name(code)


@dataclass
class _Range:
    start: date | None
    end: date | None

    def query(self) -> str:
        parts = []
        if self.start:
            parts.append(f"start={self.start.isoformat()}")
        if self.end:
            parts.append(f"end={self.end.isoformat()}")
        return ("?" + "&".join(parts)) if parts else ""


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _range(start: str | None, end: str | None) -> _Range:
    chosen = _Range(_date(start), _date(end))
    if chosen.start and chosen.end and chosen.end < chosen.start:
        chosen.start, chosen.end = chosen.end, chosen.start
    return chosen


@dataclass
class _EventUsage:
    event: Event
    lines: list[usage.UsageLine]
    rooms: dict[int, str]

    def room_name(self, room_id: int | None) -> str:
        return self.rooms.get(room_id, "Deleted room") if room_id is not None else "No room"


async def _load(event_id: int, chosen: _Range) -> _EventUsage:
    # A batch being saved is in neither the rows nor pending(), so read both between saves. The wait comes
    # before the connection, as in a save, so a page waiting here never holds one the save needs.
    async with usage.meter.settled(), get_session() as session:
        event = await session.get(Event, event_id)
        if event is None or event.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Event not found.")
        query = select(UsageRecord).where(UsageRecord.event_id == event_id)
        lower, upper = usage.day_range(chosen.start, chosen.end)
        if lower is not None:
            query = query.where(UsageRecord.period_start >= lower)
        if upper is not None:
            query = query.where(UsageRecord.period_start < upper)
        db_rows = list((await session.execute(query)).scalars())
        rooms = {room.id: room.display_name for room in await list_rooms_for_event(session, event_id, limit=None)}
        pending = usage.meter.pending()
    lines = usage.lines_for_event(
        db_rows,
        pending,
        event_id=event.id,
        event_slug=event.slug,
        room_ids=rooms.keys(),
        start=chosen.start,
        end=chosen.end,
    )
    return _EventUsage(event, lines, rooms)


@router.get("/admin/events/{event_id}/usage/", dependencies=[Depends(require_event_owner)])
async def event_usage(request: Request, event_id: int, start: str | None = None, end: str | None = None):
    chosen = _range(start, end)
    data = await _load(event_id, chosen)
    rows = [
        {
            "room": data.room_name(line.room_id),
            "service": SERVICE_LABELS.get(line.service, line.service),
            "provider": _provider(line),
            "model": line.model,
            "language": _language(line.language_code),
            "amount": _format(line.quantity, line.unit),
        }
        for line in usage.whole_range(data.lines)
    ]
    admin_flags = await get_access_flags(request, event_id=event_id)
    return templates.TemplateResponse(
        request=request,
        name="admin/usage.html",
        context={
            "event": data.event,
            "rows": rows,
            "summary": _summary(data.lines),
            "chosen": chosen,
            "has_range": bool(chosen.start or chosen.end),
            **admin_flags,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/events/{event_id}/usage/export", dependencies=[Depends(require_event_owner)])
async def event_usage_export(event_id: int, start: str | None = None, end: str | None = None) -> Response:
    """One CSV row per UTC day, room, service, provider, model and language. Honours the page's dates."""
    chosen = _range(start, end)
    data = await _load(event_id, chosen)
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(("Date (UTC)", "Room", "Service", "Provider", "Model", "Language", "Amount", "Unit"))
    for line in data.lines:
        minutes = line.unit == "seconds"
        writer.writerow(
            (
                line.day.isoformat(),
                _csv_text(data.room_name(line.room_id)),
                SERVICE_LABELS.get(line.service, line.service),
                _csv_text(_provider(line)),
                _csv_text(line.model),
                _csv_text(_language(line.language_code)),
                f"{line.quantity / 60:.2f}" if minutes else str(round(line.quantity)),
                "minutes" if minutes else line.unit,
            )
        )
    suffix = "".join(f"-{day.isoformat()}" for day in (chosen.start, chosen.end) if day)
    filename = f"{data.event.slug}-usage{suffix}.csv"
    return Response(
        content="\ufeff" + output.getvalue(),  # BOM so spreadsheet apps read UTF-8 names correctly
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )
