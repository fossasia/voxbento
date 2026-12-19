from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import IntegrityError

from portal.auth import get_access_flags, require_admin_csrf, require_event_owner, require_owner_or_coordinator
from portal.database import (
    create_meeting_report,
    get_event_by_id,
    get_meeting_report,
    get_session,
    list_meeting_reports,
)
from portal.meeting_analysis.channels import (
    Channel,
    list_channels,
    session_choice,
    translated_lines,
    translation_languages,
)
from portal.meeting_analysis.constants import (
    IN_PROGRESS,
    PROVIDER_LABELS,
    STATUS_DONE,
    STATUS_PENDING,
    STATUS_QUEUED,
    model_for,
)
from portal.meeting_analysis.export import report_markdown
from portal.meeting_analysis.prompts import format_offset, transcript_lines
from portal.meeting_analysis.schema import load_sections
from portal.meeting_analysis.sessions import describe_range
from portal.meeting_analysis.worker import (
    mark_interrupted_reports,
    report_lines,
    room_busy,
    start_analysis,
    start_batch,
)
from portal.models import MeetingReport
from portal.room_setup import language_name
from portal.routers.admin import room_in_event, templates
from portal.utils import reject_unstorable_path_ids, safe_redirect, verify_same_origin
from portal.workspace_routing import management_url

router = APIRouter(dependencies=[Depends(reject_unstorable_path_ids)])


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


__all__ = ["Channel", "router"]


WORDS_PER_MINUTE = 200


def _report_view(report: MeetingReport) -> dict:
    sections = load_sections(report.sections_json)
    words = len(report.summary.split()) + sum(len(point.split()) for s in sections for point in s.points)
    started, ended, covered = report.session_started_at, report.session_ended_at, report.covered_until
    return {
        "report": report,
        "session_range": describe_range(started, ended) if started and ended else "",
        "covered_range": describe_range(started, covered) if report.truncated and started and covered else "",
        "title": report.title or report.channel_label,
        "provider_label": PROVIDER_LABELS.get(report.provider, report.provider),
        "sections": sections,
        "read_minutes": max(1, round(words / WORDS_PER_MINUTE)),
    }


async def _room_report(session, event_id: int, room_id: int, report_id: int) -> MeetingReport:
    await room_in_event(session, event_id, room_id)
    report = await get_meeting_report(session, report_id)
    if report is None or report.room_id != room_id or report.event_id != event_id:
        raise HTTPException(status_code=404, detail="Report not found.")
    return report


@router.get("/admin/events/{event_id}/rooms/{room_id}/analysis/", dependencies=[Depends(require_owner_or_coordinator)])
async def room_analysis_page(request: Request, event_id: int, room_id: int):
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await room_in_event(session, event_id, room_id)
        await mark_interrupted_reports(session, room_id)
        reports = await list_meeting_reports(session, room_id)
        channels = await list_channels(session, room)
        languages = await translation_languages(session, room)
    admin_flags = await get_access_flags(request, event_id=event_id, room_id=room_id)
    return templates.TemplateResponse(
        request=request,
        name="admin/room_analysis.html",
        context={
            "event": event,
            "room": room,
            "channels": channels,
            "languages": languages,
            "describe_range": describe_range,
            "reports": [_report_view(report) for report in reports],
            "in_progress": any(report.status in IN_PROGRESS for report in reports),
            "provider_label": PROVIDER_LABELS.get(event.meeting_analysis_provider, event.meeting_analysis_provider),
            "model": model_for(event.meeting_analysis_provider, event.meeting_analysis_model),
            "error": request.query_params.get("error", ""),
            **admin_flags,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/analysis/",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def room_analysis_generate(
    request: Request,
    event_id: int,
    room_id: int,
    channel: str = Form(""),
    stretch: str = Form("", alias="session"),
    language: str = Form(""),
):
    if not verify_same_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin.")
    page = f"events/{event_id}/rooms/{room_id}/analysis/"
    query = {"panel": "1"} if request.query_params.get("panel") == "1" else {}
    try:
        report_ids = await _create_reports(event_id, room_id, stretch or channel, language.strip())
    except IntegrityError:
        query["error"] = "busy"
    except _Refused as refused:
        query["error"] = refused.reason
    else:
        if len(report_ids) == 1:
            start_analysis(report_ids[0])
        else:
            start_batch(report_ids)
    if query:
        page += "?" + urlencode(query)
    return safe_redirect(url=management_url(request, page), status_code=status.HTTP_303_SEE_OTHER)


async def _create_reports(event_id: int, room_id: int, choice: str, language: str = "") -> list[int]:
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await room_in_event(session, event_id, room_id)
        if not event.meeting_analysis_enabled:
            raise _Refused("disabled")
        await mark_interrupted_reports(session, room_id)
        if await room_busy(session, room_id):
            raise _Refused("busy")
        picked = session_choice(await list_channels(session, room), choice)
        if picked is None:
            raise _Refused("channel")
        chosen, stretch = picked
        languages = [language]
        if language == "*":
            languages = [""]
            for code, _ in await translation_languages(session, room):
                if await translated_lines(session, room, chosen, stretch, code):
                    languages.append(code)
        elif language and not await translated_lines(session, room, chosen, stretch, language):
            raise _Refused("language")
        ids = []
        for language in languages:
            label = f"{chosen.label} ({language_name(language)} translation)" if language else chosen.label
            language_code = language or chosen.language_code
            report = await create_meeting_report(
                session,
                event_id=event_id,
                room_id=room_id,
                channel_id=chosen.id,
                channel_label=label[:200],
                language_code=language_code,
                transcript_language=language or None,
                provider=event.meeting_analysis_provider,
                model=model_for(event.meeting_analysis_provider, event.meeting_analysis_model),
                status=STATUS_QUEUED if ids else STATUS_PENDING,
                session_started_at=stretch.started_at,
                session_ended_at=stretch.ended_at,
            )
            ids.append(report.id)
        return ids


@router.get(
    "/admin/events/{event_id}/rooms/{room_id}/analysis/{report_id}/",
    dependencies=[Depends(require_owner_or_coordinator)],
)
async def room_analysis_report(request: Request, event_id: int, room_id: int, report_id: int):
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await room_in_event(session, event_id, room_id)
        await mark_interrupted_reports(session, room_id)
        report = await _room_report(session, event_id, room_id, report_id)
        segments = []
        if report.status == STATUS_DONE and report.last_segment_id is not None:
            segments = await report_lines(session, report, covered_only=True)
    admin_flags = await get_access_flags(request, event_id=event_id, room_id=room_id)
    transcript = [
        (format_offset(line.offset_seconds), line.text)
        for line in transcript_lines(segments, report.session_started_at)
    ]
    return templates.TemplateResponse(
        request=request,
        name="admin/room_analysis_report.html",
        context={"event": event, "room": room, "view": _report_view(report), "transcript": transcript, **admin_flags},
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/admin/events/{event_id}/rooms/{room_id}/analysis/{report_id}.md",
    dependencies=[Depends(require_owner_or_coordinator)],
)
async def room_analysis_markdown(event_id: int, room_id: int, report_id: int):
    async with get_session() as session:
        report = await _room_report(session, event_id, room_id, report_id)
        if report.status != STATUS_DONE:
            raise HTTPException(status_code=404, detail="This report isn't ready.")
        event = await get_event_by_id(session, event_id)
        room = await room_in_event(session, event_id, room_id)
        body = report_markdown(report, event, room)
    return Response(
        body,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="meeting-report-{room_id}-{report_id}.md"',
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/api/admin/events/{event_id}/rooms/{room_id}/analysis/{report_id}",
    dependencies=[Depends(require_owner_or_coordinator)],
)
async def room_analysis_status(event_id: int, room_id: int, report_id: int):
    async with get_session() as session:
        await room_in_event(session, event_id, room_id)
        await mark_interrupted_reports(session, room_id)
        report = await _room_report(session, event_id, room_id, report_id)
        body = {"id": report.id, "status": report.status, "error": report.error}
    return JSONResponse(body, headers={"Cache-Control": "no-store"})
