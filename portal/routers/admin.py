from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import posixpath
import re
import secrets
import urllib.parse
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pycountry
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload
from starlette.datastructures import FormData

from portal import live_demo, live_demo_ai, meeting_source
from portal import roles as roles_module
from portal.auth import (
    ADMIN_CSRF_COOKIE,
    INVALID_DISPLAY_NAME,
    clean_display_name,
    coordinates_room,
    display_name_left_blank,
    get_access_flags,
    get_accessible_event_ids,
    get_current_user,
    require_admin,
    require_admin_csrf,
    require_event_owner,
    require_hosting_access,
    require_owner_or_coordinator,
    require_room_event_access,
    require_user,
    resolve_principal,
    resolve_request_principal,
)
from portal.booth_identity import (
    make_booth_id,
    make_mediamtx_path,
    validate_booth_language_code,
    validate_event_slug,
)
from portal.config import settings
from portal.connected_apps import disconnect_app, list_connected_apps
from portal.crypto import encrypt_val
from portal.database import (
    USER_FILTERS,
    USER_SORT_COLUMNS,
    close_hosting_request,
    count_active_admins,
    count_events,
    count_users,
    create_api_key,
    create_auth_token,
    create_booth,
    create_event_with_owner,
    create_invite_token,
    create_room,
    create_user,
    delete_booth,
    delete_event,
    delete_room,
    get_api_keys_for_event,
    get_booth_by_id,
    get_db_session,
    get_developer_account,
    get_event_by_id,
    get_event_by_slug,
    get_event_by_slug_any,
    get_hosting_request,
    get_invite_token,
    get_open_hosting_request,
    get_room_by_id,
    get_room_by_submission_id,
    get_session,
    get_user_by_email,
    get_user_by_id,
    list_all_booths_for_events,
    list_booth_memberships_for_user,
    list_booths_for_event,
    list_booths_for_room,
    list_events,
    list_memberships_for_booth,
    list_memberships_for_event,
    list_memberships_for_room,
    list_memberships_for_user,
    list_open_hosting_requests,
    list_room_memberships_for_user,
    list_rooms_for_event,
    list_tokens_for_booth,
    list_users,
    remove_booth_membership,
    remove_event_membership,
    remove_room_membership,
    revoke_api_key,
    revoke_invite_token,
    set_booth_membership,
    set_event_membership,
    set_room_membership,
    update_event,
)
from portal.exceptions import RedirectRequired
from portal.globals import _JS_CACHE_BUST, asset_version_context, booths
from portal.hosting_requests import DECLINE_REASON_MAX, format_event_dates, multi_line
from portal.meeting_analysis.constants import DEFAULT_MODELS as ANALYSIS_DEFAULT_MODELS
from portal.meeting_analysis.constants import MAX_MODEL_LENGTH as ANALYSIS_MAX_MODEL_LENGTH
from portal.meeting_analysis.constants import PROVIDER_LABELS as ANALYSIS_PROVIDER_LABELS
from portal.models import (
    HOSTING_REQUEST_DECLINED,
    HOSTING_REQUEST_GRANTED,
    HOSTING_REQUEST_OPEN,
    TOKEN_TYPE_HOSTING_INVITE,
    TOKEN_TYPE_MAGIC_LINK,
    AIVocabularyEntry,
    AuthToken,
    BoothMembership,
    BoothTranslationLanguage,
    DBBooth,
    EmailDelivery,
    EmailTemplate,
    Event,
    EventMembership,
    HostingRequest,
    LiveDemoSettings,
    Room,
    RoomMembership,
    RoomTranslationLanguage,
    TranscriptSegment,
    TranscriptTranslation,
    User,
    utc_now,
)
from portal.my_events import list_my_events
from portal.notifications import (
    NOTIFICATIONS,
    default_logo_url,
    email_branding,
    get_definition,
    preview_notification,
    publish_draft,
    queue_notification,
    save_draft,
    save_email_branding,
    template_content,
)
from portal.overlay_channels import overlay_channels
from portal.program_ingest import room_lock
from portal.rate_limit import check_rate_limit
from portal.roles import EVENT_OWNER, assignment_error, role_label
from portal.room_setup import (
    AI_VOICE,
    EngineCatalog,
    RoomPlan,
    RoomSummary,
    apply_plan,
    blank_plan,
    booth_speech_models,
    brand_name,
    default_jitsi_url,
    engine_catalog,
    load_snapshot,
    parse_plan,
    room_audio_choice,
    server_unavailable_reason,
    summarize,
    voice_languages_for,
    youtube_route,
)
from portal.room_setup import ALL_LANGUAGES as ROOM_ALL_LANGUAGES
from portal.room_setup import COMMON_LANGUAGES as ROOM_COMMON_LANGUAGES
from portal.room_setup import DELIVERY_EXPLANATIONS as ROOM_DELIVERY_EXPLANATIONS
from portal.room_setup import DELIVERY_HINTS as ROOM_DELIVERY_HINTS
from portal.room_setup import DELIVERY_LABELS as ROOM_DELIVERY_LABELS
from portal.room_setup import LANGUAGE_NAMES as ROOM_LANGUAGE_NAMES
from portal.room_setup import SPEECH_MODELS as ROOM_SPEECH_MODELS
from portal.room_setup import VOICE_PRESETS as ROOM_VOICE_PRESETS
from portal.room_setup import language_name as room_language_name
from portal.tasks import track_task
from portal.team import INVALID_EMAIL, TeamError, clean_email, load_team
from portal.team import ROLE_CHOICES as TEAM_ROLE_CHOICES
from portal.team import add_member as add_team_member
from portal.team import create_invite_link as create_team_invite_link
from portal.team import parse_place as parse_team_place
from portal.team import remove_assignment as remove_team_assignment
from portal.team import revoke_invite_link as revoke_team_invite_link
from portal.transcription import ALLOWED_MODELS, ProviderConfig, ProviderEnum, get_api_key
from portal.transcription.constants import RETIRED_OPENAI_REALTIME_MODELS
from portal.transcription.worker import (
    State,
    WorkerCapacityError,
    active_workers,
    start_transcription_worker,
    stop_transcription_worker,
    wait_for_worker_start,
)
from portal.translations.constants import (
    LIBRETRANSLATE_MODEL_ID,
    RETIRED_TRANSLATION_MODELS,
    TRANSLATION_MODELS,
    TranslationProviderEnum,
)
from portal.translations.metrics import translation_metrics
from portal.translations.model_languages import language_support_error
from portal.translations.vocabulary import (
    VocabularyOverlapIndex,
    VocabularyScopeError,
    parse_vocabulary_csv,
    serialize_vocabulary_csv,
    validate_vocabulary_scope,
)
from portal.tts.worker import invalidate_config as invalidate_tts_config
from portal.user_admin import ERROR_MESSAGES as USER_ADMIN_ERRORS
from portal.user_admin import FIELDS as USER_ACCESS_FIELDS
from portal.user_admin import AccessChange, UserAdminError, delete_user_account, is_last_active_admin, set_user_access
from portal.user_menu import MY_EVENTS_URL, resolve_user_menu, user_menu_context
from portal.utils import _check_mediamtx, _make_jitsi_url, get_client_ip, safe_redirect, verify_same_origin
from portal.websockets.manager import broadcast_transcription, manager
from portal.websockets.revocation import end_deleted_booths, revoke_booths_for_deleted_entity, revoke_membership_push
from portal.workspace_routing import management_template_context, management_url

_BASE_DIR = Path(__file__).resolve().parent.parent

logger = logging.getLogger(__name__)
templates = Jinja2Templates(
    directory=str(_BASE_DIR / "templates"),
    context_processors=[management_template_context, user_menu_context, asset_version_context],
)
# Templates read role names and labels from portal.roles (#757).
templates.env.globals["roles"] = roles_module
templates.env.globals["brand_name"] = brand_name
templates.env.filters["role_label"] = role_label

# Model names go into provider request paths (Gemini), so only allow characters model IDs use.
_ANALYSIS_MODEL_RE = re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._:/@+-]*")


def _apply_api_key_updates(
    event: Event,
    updates: tuple[tuple[str, str | None, bool | None], ...],
) -> None:
    for attribute, value, clear in updates:
        if clear:
            setattr(event, attribute, None)
        elif value and (trimmed_value := value.strip()):
            setattr(event, attribute, encrypt_val(trimmed_value))


INVITE_LINK_SECONDS = 7 * 86400


async def _send_admin_invite(session, user: User, role_name: str, context_name: str, target_url: str):
    token_val = secrets.token_hex(32)
    # Invitations wait in an inbox, so they last as long as hosting invitations, not a sign-in link's 15 minutes.
    token = await create_auth_token(
        session,
        jti=token_val,
        user_id=user.id,
        token_type=TOKEN_TYPE_MAGIC_LINK,
        expires_in_seconds=INVITE_LINK_SECONDS,
    )
    invite_url = f"{settings.public_base_url}/auth/magic/{token_val}?next={urllib.parse.quote(target_url)}"
    await queue_notification(
        session,
        "role_assignment",
        user.email,
        {"role_name": roles_module.role_label(role_name), "context_name": context_name, "invite_url": invite_url},
        expires_at=token.expires_at,
        idempotency_key=f"role-invite:{token_val}",
        auth_token_id=token.id,
    )


# Loads the signed-in person once per request for the shared header and user menu.
router = APIRouter(dependencies=[Depends(resolve_user_menu)])


def _email_sample_context(key: str) -> dict[str, object]:
    """Use non-sensitive links and representative content in previews and test sends."""
    values: dict[str, object] = {
        "verification_link": "https://example.invalid/auth/verify/sample-link",
        "magic_link": "https://example.invalid/auth/magic/sample-link",
        "reset_link": "https://example.invalid/auth/reset/sample-link",
        "invite_url": "https://example.invalid/auth/magic/sample-link",
        "login_url": "https://example.invalid/login",
        "role_name": "Interpreter",
        "context_name": "Example Conference",
        "is_existing_user": True,
        "requester_name": "Alex Example",
        "requester_email": "alex@example.invalid",
        "organization": "Example Organization",
        "event_name": "Example Conference",
        "event_dates": "1–2 October 2026",
        "languages": "English, Spanish",
        "message": "This is a safe preview of this notification.",
        "review_url": "https://example.invalid/admin/hosting-access/",
        "display_name": "Alex",
        "firstName": "Alex",
        "lastName": "Example",
        "email": "alex@example.invalid",
        "companyName": "Example Organization",
        "phoneNumber": "+1 555 0100",
        "country": "Exampleland",
        "industry": "Events",
        "companySize": "50–100",
        "languageSupport": "English, Spanish",
        "notes": "This is a safe preview.",
        "account_url": "https://example.invalid/account",
        "reason": "We can only offer hosting to registered organizations at the moment.",
        "admin_url": "https://example.invalid/admin/",
    }
    return {name: values[name] for name in get_definition(key).variables}


def _email_definition(key: str):
    """The notification for *key*, or 404 for an unknown email type."""
    try:
        return get_definition(key)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found.") from None


async def _render_email_editor(
    request: Request,
    db: AsyncSession,
    key: str,
    *,
    subject: str | None = None,
    html: str | None = None,
    error: str = "",
    status_code: int = 200,
):
    definition = _email_definition(key)
    saved_subject, saved_html, version = await template_content(db, definition.key, draft=True)
    return templates.TemplateResponse(
        request,
        "admin/email_template.html",
        {
            "definition": definition,
            "subject": saved_subject if subject is None else subject,
            "html": saved_html if html is None else html,
            "version": version,
            "error": error,
            "sample_context": _email_sample_context(definition.key),
        },
        status_code=status_code,
    )


@router.get("/admin/emails/", dependencies=[Depends(require_admin)])
async def admin_emails(
    request: Request, db: AsyncSession = Depends(get_db_session), error: str = "", logo_url: str | None = None
):
    deliveries = list(
        (await db.scalars(select(EmailDelivery).order_by(EmailDelivery.created_at.desc()).limit(20))).all()
    )
    template_keys = set((await db.scalars(select(EmailTemplate.key))).all())
    counts = dict((await db.execute(select(EmailDelivery.status, func.count()).group_by(EmailDelivery.status))).all())
    branding = await email_branding(db)
    return templates.TemplateResponse(
        request,
        "admin/emails.html",
        {
            "notifications": NOTIFICATIONS,
            "template_keys": template_keys,
            "deliveries": deliveries,
            "counts": counts,
            "labels": {definition.key: definition.label for definition in NOTIFICATIONS},
            "branding": branding,
            "logo_url": (branding.logo_url or "") if logo_url is None else logo_url,
            "default_logo_url": default_logo_url(preview=True),
            "error": error,
        },
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
    )


@router.post("/admin/emails/branding", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_email_branding(
    request: Request,
    show_logo: str = Form(""),
    logo_url: str = Form(""),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not verify_same_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin.")
    try:
        await save_email_branding(db, show_logo=show_logo == "on", logo_url=logo_url, editor_id=int(user["sub"]))
    except ValueError as exc:
        return await admin_emails(request, db, error=str(exc), logo_url=logo_url)
    return safe_redirect(url="/admin/emails/?branding=1", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/admin/live-demo/", dependencies=[Depends(require_admin)])
async def admin_live_demo(
    request: Request,
    db: AsyncSession = Depends(get_db_session),
    error: str = "",
    form: dict[str, object] | None = None,
):
    """Switch the home-page live demo on or off and set its limits and glossary."""
    demo = await live_demo.load_settings(db)
    values: dict[str, object] = form or {
        "enabled": demo.enabled,
        "voice_enabled": demo.voice_enabled,
        "whisper_model": demo.whisper_model,
        "max_sessions": demo.max_sessions,
        "max_session_seconds": demo.max_session_seconds,
        "sessions_per_ip_per_hour": demo.sessions_per_ip_per_hour,
        "max_targets": demo.max_targets,
        "glossary": demo.glossary_text,
        "ai_source": demo.ai_source,
        "daily_minutes": demo.daily_minutes,
    }
    row = await db.get(LiveDemoSettings, 1)
    if form is None:
        values.update({name: getattr(row, name) if row else default for name, default in live_demo_ai.DEFAULTS.items()})
    return templates.TemplateResponse(
        request,
        "admin/live_demo.html",
        {
            "demo": demo,
            "form": values,
            "whisper_models": live_demo.WHISPER_MODELS,
            "limits": live_demo.SETTING_LIMITS,
            "active_sessions": live_demo.active_sessions(),
            "models_ready": live_demo.models_ready(demo),
            "models_loading": live_demo.models_loading(),
            "voice_installed": live_demo.voice_installed(),
            "glossary_count": len(demo.glossary),
            "speech_choices": live_demo_ai.SPEECH_CHOICES,
            "translation_choices": live_demo_ai.TRANSLATION_CHOICES,
            "voice_choices": live_demo_ai.VOICE_CHOICES,
            "saved_keys": {
                service: bool(row and getattr(row, f"encrypted_{service}_key"))
                for service in ("speech", "translation", "voice")
            },
            "minutes_used_today": round(live_demo.minutes_used_today(), 1),
            "error": error,
        },
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
    )


@router.post("/admin/live-demo/", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_live_demo_save(
    request: Request,
    enabled: str = Form(""),
    voice_enabled: str = Form(""),
    whisper_model: str = Form("base"),
    max_sessions: str = Form(""),
    max_session_seconds: str = Form(""),
    sessions_per_ip_per_hour: str = Form(""),
    max_targets: str = Form(""),
    glossary: str = Form(""),
    ai_source: str = Form(live_demo.AI_BUILT_IN),
    speech_choice: str = Form("local|base"),
    translation_choice: str = Form("local|nllb-200-distilled-600M"),
    voice_provider: str = Form("supertonic"),
    voice: str = Form(""),
    persona: str = Form(""),
    style: str = Form(""),
    speech_key: str = Form(""),
    translation_key: str = Form(""),
    voice_key: str = Form(""),
    clear_speech_key: str = Form(""),
    clear_translation_key: str = Form(""),
    clear_voice_key: str = Form(""),
    daily_minutes: str = Form(""),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not verify_same_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin.")
    form = {
        "enabled": enabled == "on",
        "voice_enabled": voice_enabled == "on",
        "whisper_model": whisper_model,
        "max_sessions": max_sessions,
        "max_session_seconds": max_session_seconds,
        "sessions_per_ip_per_hour": sessions_per_ip_per_hour,
        "max_targets": max_targets,
        "glossary": glossary,
        "ai_source": ai_source,
        "speech_choice": speech_choice,
        "translation_choice": translation_choice,
        "voice_provider": voice_provider,
        "voice": voice,
        "persona": persona,
        "style": style,
        "daily_minutes": daily_minutes,
    }
    try:
        options = {name: form[name] for name in live_demo_ai.DEFAULTS}
        await live_demo.save_settings(
            db,
            **{k: v for k, v in form.items() if k not in options},
            ai_options=options,
            api_keys={"speech": speech_key, "translation": translation_key, "voice": voice_key},
            clear_keys=frozenset(
                service
                for service, clear in (
                    ("speech", clear_speech_key),
                    ("translation", clear_translation_key),
                    ("voice", clear_voice_key),
                )
                if clear == "on"
            ),
            editor_id=int(user["sub"]),
        )
    except live_demo.DemoSettingsError as exc:
        return await admin_live_demo(request, db, error=str(exc), form=form)
    return safe_redirect(url="/admin/live-demo/?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/live-demo/warm-up", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_live_demo_warm_up(request: Request, db: AsyncSession = Depends(get_db_session)):
    """Load the demo's models in the background, so the first visitor doesn't wait for a download."""
    if not verify_same_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin.")
    demo = await live_demo.load_settings(db)
    if not live_demo.models_ready(demo):
        # track_task logs a failed load.
        track_task(asyncio.create_task(live_demo.warm_up(demo), name="live-demo-warm-up"))
    return safe_redirect(url="/admin/live-demo/?loading=1", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/admin/emails/{key}/", dependencies=[Depends(require_admin)])
async def admin_email_template(key: str, request: Request, db: AsyncSession = Depends(get_db_session)):
    return await _render_email_editor(request, db, key)


@router.get("/admin/emails/{key}/preview", dependencies=[Depends(require_admin)])
async def admin_email_preview(key: str, db: AsyncSession = Depends(get_db_session)) -> Response:
    definition = _email_definition(key)
    html = await preview_notification(db, definition.key, _email_sample_context(definition.key))
    return Response(
        html,
        media_type="text/html",
        headers={
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src 'self' https:"
        },
    )


@router.post("/admin/emails/{key}/draft", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_email_save_draft(
    key: str,
    request: Request,
    subject: str = Form(...),
    html: str = Form(...),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not verify_same_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin.")
    safe_key = _email_definition(key).key
    try:
        await save_draft(db, safe_key, subject, html, int(user["sub"]))
    except ValueError as exc:
        return await _render_email_editor(
            request, db, safe_key, subject=subject, html=html, error=str(exc), status_code=status.HTTP_400_BAD_REQUEST
        )
    return safe_redirect(url=f"/admin/emails/{safe_key}/?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/emails/{key}/publish", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_email_publish(
    key: str,
    request: Request,
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not verify_same_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin.")
    safe_key = _email_definition(key).key
    try:
        await publish_draft(db, safe_key, int(user["sub"]))
    except ValueError as exc:
        return await _render_email_editor(
            request, db, safe_key, error=str(exc), status_code=status.HTTP_400_BAD_REQUEST
        )
    return safe_redirect(url=f"/admin/emails/{safe_key}/?published=1", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/emails/{key}/test", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_email_test(
    key: str,
    request: Request,
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not verify_same_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin.")
    safe_key = _email_definition(key).key
    await queue_notification(
        db,
        safe_key,
        str(user["email"]),
        _email_sample_context(safe_key),
        idempotency_key=f"email-test:{safe_key}:{user['sub']}:{utc_now().isoformat()}",
    )
    return safe_redirect(url=f"/admin/emails/{safe_key}/?test=1", status_code=status.HTTP_303_SEE_OTHER)


def _slugify(text: str) -> str:
    """Derive a URL-safe event slug from free text."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower())
    return slug.strip("-")


async def _room_has_booth_language(session: AsyncSession, room_id: int, language_code: str) -> bool:
    existing = await session.scalar(
        select(DBBooth.id).where(DBBooth.room_id == room_id, DBBooth.language_code == language_code)
    )
    return existing is not None


async def _create_booth_unless_duplicate(
    *, event_id: int, room_id: int, language_code: str, language_name: str
) -> bool:
    """Create a booth for a room unless a booth with that language already exists."""
    # Validated before the session opens, so a rejected code provisions nothing.
    # Both callers already handle ValueError from this helper.
    language_code = validate_booth_language_code(language_code)
    try:
        async with get_session() as session:
            room = await get_room_by_id(session, room_id)
            if room is None or room.event_id != event_id:
                raise ValueError(f"Room {room_id} does not belong to event {event_id}.")
            if await _room_has_booth_language(session, room_id, language_code):
                return False
            await create_booth(
                session,
                event_id=event_id,
                room_id=room_id,
                language_code=language_code,
                language_name=language_name,
            )
    except IntegrityError:
        async with get_session() as session:
            if await _room_has_booth_language(session, room_id, language_code):
                return False
        raise
    return True


async def _management_event_ids(request: Request, user_id: int | None) -> set[int] | None:
    """Return events appropriate to the active management namespace."""
    is_admin, allowed_event_ids = await get_accessible_event_ids(request, user_id=user_id)
    if not getattr(request.state, "is_workspace", False) or is_admin or user_id is None:
        return allowed_event_ids

    async with get_session() as session:
        memberships = await list_memberships_for_user(session, user_id)
    return {membership.event_id for membership in memberships if membership.role == EVENT_OWNER}


@router.get("/mission-control/")
async def mission_control_list(request: Request, user=Depends(require_user), page: int = 1):
    is_admin, allowed_event_ids = await get_accessible_event_ids(request, user_id=int(user["sub"]))
    async with get_session() as session:
        limit = 20
        offset = (page - 1) * limit
        total_events = await count_events(session, allowed_event_ids=allowed_event_ids)
        accessible_events = await list_events(session, limit=limit, offset=offset, allowed_event_ids=allowed_event_ids)
    total_pages = max(1, math.ceil(total_events / limit))
    return templates.TemplateResponse(
        request=request,
        name="mission_control/event_list.html",
        context={
            "events": accessible_events,
            "is_admin": is_admin,
            "is_event_owner": True,
            "is_room_coordinator": True,
            "active_nav": "mission-control",
            "page": page,
            "total_pages": total_pages,
        },
    )


def _mission_control_reports(event: Event, room_id: int, principal: dict, is_admin: bool) -> dict | None:
    if not event.meeting_analysis_enabled:
        return None
    prefix = "/workspace" if not is_admin and event.id in principal["owned_event_ids"] else "/admin"
    return {"url": f"{prefix}/events/{event.id}/rooms/{room_id}/analysis/"}


@router.get("/mission-control/{event_slug}/")
async def mission_control_grid(request: Request, event_slug: str, user=Depends(require_user)):
    is_admin, _ = await get_accessible_event_ids(request, user_id=int(user["sub"]))
    async with get_session() as session:
        event = await get_event_by_slug(session, event_slug)
        if not event:
            raise HTTPException(status_code=404, detail="Event not found")
        allowed_room_ids = None
        principal = await resolve_request_principal(request, session)
        if not is_admin and event.id not in principal["owned_event_ids"]:
            # Room coordinators see the rooms they coordinate (all of them when given for the whole event).
            rooms = await list_rooms_for_event(session, event.id)
            allowed_room_ids = {r.id for r in rooms if coordinates_room(principal, r.id, event.id)}
            if not allowed_room_ids:
                raise HTTPException(status_code=403, detail="Access denied. Event owner or Room coordinator required.")
        db_booths = await list_booths_for_event(session, event.id)
        event_booths = []
        for db_b in db_booths:
            if allowed_room_ids is not None and db_b.room_id not in allowed_room_ids:
                continue
            booth_id = make_booth_id(event.slug, db_b.room_id, db_b.language_code)
            in_mem = booths._booths.get(booth_id)
            if in_mem is not None:
                state = in_mem.as_public_dict()
            else:
                mtx_path = db_b.mediamtx_path
                state = {
                    "booth_id": booth_id,
                    "event_slug": event.slug,
                    "language_code": db_b.language_code,
                    "language": db_b.language_name,
                    "instance": "primary",
                    "mediamtx_path": mtx_path,
                    "room_id": db_b.room_id,
                    "channel_id": mtx_path,
                    "active_interpreter_id": None,
                    "handoff_state": "idle",
                    "handoff_initiator_id": None,
                    # Broadcast on/off is live, in-memory session state owned by
                    # Mission Control. A booth with no active session is off.
                    "broadcast_unlocked": False,
                    "ingest_status": "disconnected",
                    "participants": [],
                    "chat_messages": [],
                }
            state["room_name"] = db_b.room.display_name if db_b.room else "Unknown Room"
            event_booths.append(state)
        # One section per room the person may control, even before it has booths, with what
        # the floor-caption control needs. Program ingest starts captions on its own.
        translating_rooms = set(
            await session.scalars(
                select(DBBooth.room_id).where(DBBooth.event_id == event.id, DBBooth.translation_enabled.is_(True))
            )
        )
        mc_rooms = [
            {
                "id": room.id,
                "name": room.display_name,
                "floor_captions": room.has_floor_captions,
                "floor_source": room.floor_source or "jitsi_bot",
                "reports": _mission_control_reports(event, room.id, principal, is_admin),
                "translation": room.floor_translation_enabled or room.id in translating_rooms,
            }
            for room in await list_rooms_for_event(session, event.id)
            if allowed_room_ids is None or room.id in allowed_room_ids
        ]
    return templates.TemplateResponse(
        request=request,
        name="mission_control/grid.html",
        context={
            "event": event,
            "booths": event_booths,
            "mc_config": {
                "eventSlug": event.slug,
                "whipBase": settings.mediamtx_whip_base,
                "rooms": mc_rooms,
                "booths": event_booths,
            },
            "whip_base": settings.mediamtx_whip_base,
            "js_version": _JS_CACHE_BUST,
            "active_nav": "mission-control",
            "is_admin": is_admin,
            "is_event_owner": True,
            "is_room_coordinator": True,
        },
    )


@router.get("/admin/login")
async def admin_login_page():
    """Retired admin sign-in page; everyone signs in through ``/login``."""
    return safe_redirect(url="/login?next=/admin/", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/admin/logout")
async def admin_logout():
    response = safe_redirect(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie("admin_token")
    response.delete_cookie("user_token")
    response.delete_cookie("session_token")
    response.delete_cookie(ADMIN_CSRF_COOKIE)
    return response


@router.get("/workspace")
@router.get("/workspace/")
async def my_events_page(request: Request):
    """ "My events": every event the signed-in person has a role in (#766)."""
    principal = request.state.principal
    user = principal["user"]
    if user is None:
        return safe_redirect(url="/login?next=/workspace/", status_code=status.HTTP_303_SEE_OTHER)
    request.state.is_workspace = True
    async with get_session() as session:
        my_events = await list_my_events(session, user.id)
        open_hosting_request = await get_open_hosting_request(session, user.id)
    return templates.TemplateResponse(
        request=request,
        name="admin/my_events.html",
        context={
            "my_events": my_events,
            "can_create_events": principal["can_host"] or principal["is_admin"],
            "open_hosting_request": open_hosting_request,
        },
    )


@router.get("/admin/", dependencies=[Depends(require_owner_or_coordinator)])
async def admin_dashboard(request: Request, page: int = 1):
    admin_flags = await get_access_flags(request)
    user = await get_current_user(request)
    user_id = int(user["sub"]) if user and user.get("sub") else None
    allowed_event_ids = await _management_event_ids(request, user_id)
    limit = 20
    offset = (page - 1) * limit
    async with get_session() as session:
        total_events = await count_events(session, allowed_event_ids=allowed_event_ids)
        events = await list_events(session, limit=limit, offset=offset, allowed_event_ids=allowed_event_ids)
        if not admin_flags.get("is_admin") and user:
            if len(events) == 1 and total_events == 1:
                return safe_redirect(
                    url=management_url(request, f"events/{events[0].id}/"),
                    status_code=status.HTTP_303_SEE_OTHER,
                )
        event_ids = [ev.id for ev in events]
        booths_by_event = await list_all_booths_for_events(session, event_ids)
        event_data = []
        for ev in events:
            db_booths = booths_by_event.get(ev.id, [])
            booth_statuses = []
            for b in db_booths:
                booth_id = make_booth_id(ev.slug, b.room_id, b.language_code)
                mem_booth = booths.get_booth_sync(booth_id)
                is_live = mem_booth is not None and mem_booth.ingest_status == "connected"
                booth_statuses.append({"db": b, "booth_id": booth_id, "is_live": is_live})
            event_data.append(
                {
                    "event": ev,
                    "booths": booth_statuses,
                    "live_count": sum((1 for bs in booth_statuses if bs["is_live"])),
                    "total_booths": len(booth_statuses),
                }
            )
    mediamtx_ok = await _check_mediamtx()
    total_pages = max(1, math.ceil(total_events / limit))
    return templates.TemplateResponse(
        request=request,
        name="admin/dashboard.html",
        context={
            "event_data": event_data,
            "mediamtx_ok": mediamtx_ok,
            "page": page,
            "total_pages": total_pages,
            **admin_flags,
        },
    )


@router.get("/admin/events/", dependencies=[Depends(require_owner_or_coordinator)])
async def admin_event_list(request: Request, page: int = 1, search: str | None = None):
    requested_page = page
    search = (search or "").strip() or None
    admin_flags = await get_access_flags(request)
    user = await get_current_user(request)
    user_id = int(user["sub"]) if user and user.get("sub") else None
    allowed_event_ids = await _management_event_ids(request, user_id)
    limit = 20
    async with get_session() as session:
        total_events = await count_events(session, allowed_event_ids=allowed_event_ids, search=search)
        total_pages = max(1, math.ceil(total_events / limit))
        page = min(max(page, 1), total_pages)
        offset = (page - 1) * limit
        events = await list_events(
            session, limit=limit, offset=offset, allowed_event_ids=allowed_event_ids, search=search
        )
    return templates.TemplateResponse(
        request=request,
        name="admin/event_list.html",
        context={
            "events": events,
            "page": page,
            "requested_page": requested_page,
            "total_pages": total_pages,
            "total_events": total_events,
            "search": search,
            **admin_flags,
        },
    )


@router.post("/admin/events/", dependencies=[Depends(require_hosting_access), Depends(require_admin_csrf)])
async def admin_create_event(request: Request, principal: dict = Depends(require_hosting_access)):
    form = await request.form()
    slug = form.get("slug", "").strip()
    display_name = form.get("display_name", "").strip()
    if not slug or not display_name:
        return safe_redirect(url=management_url(request, "events/"), status_code=status.HTTP_303_SEE_OTHER)

    try:
        slug = validate_event_slug(slug)
    except ValueError:
        return safe_redirect(url=management_url(request, "events/"), status_code=status.HTTP_303_SEE_OTHER)

    try:
        async with get_session() as session:
            # Read-only slug pre-check before consuming rate limit
            if await get_event_by_slug(session, slug) is not None:
                return safe_redirect(url=management_url(request, "events/"), status_code=status.HTTP_303_SEE_OTHER)

            client_ip = get_client_ip(request)
            if not check_rate_limit("event_create", client_ip, max_requests=10, window_seconds=60):
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many events created. Please try again later.",
                )

            await create_event_with_owner(
                session,
                slug=slug,
                display_name=display_name,
                owner_user_id=principal["user_id"],
            )
    except HTTPException:
        raise
    except Exception:
        return safe_redirect(url=management_url(request, "events/"), status_code=status.HTTP_303_SEE_OTHER)
    return safe_redirect(url=management_url(request, "events/"), status_code=status.HTTP_303_SEE_OTHER)


# ---------------------------------------------------------------------------
# Guided setup wizard: Event → Rooms → Booths → Invite
# ---------------------------------------------------------------------------


def _sanitize_setup_return_to(return_to: str | None, event_id: int | None = None) -> str | None:
    if not return_to or not isinstance(return_to, str) or event_id is None:
        return None
    cleaned = return_to.strip().replace("\\", "")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc:
        return None
    if not cleaned.startswith("/") or cleaned.startswith("//"):
        return None
    lower_val = cleaned.lower()
    if lower_val.startswith(("/javascript:", "/data:")) or "javascript:" in lower_val:
        return None
    norm_path = posixpath.normpath(parsed.path)
    unquoted_norm = posixpath.normpath(urllib.parse.unquote(parsed.path))
    if ".." in parsed.path.split("/") or ".." in unquoted_norm.split("/"):
        return None
    valid_prefixes = (f"/admin/events/{event_id}/", f"/workspace/events/{event_id}/")
    if not any(
        norm_path.startswith(prefix) or norm_path == prefix.rstrip("/")
        for prefix in valid_prefixes
    ) or not any(
        unquoted_norm.startswith(prefix) or unquoted_norm == prefix.rstrip("/")
        for prefix in valid_prefixes
    ):
        return None
    return cleaned


@dataclass(frozen=True)
class _RoomCreationOutcome:
    room_id: int | None = None
    event: Event | None = None
    plan: RoomPlan | None = None
    catalog: EngineCatalog | None = None
    errors: Sequence[str] = ()

    @property
    def is_success(self) -> bool:
        return self.room_id is not None


_in_flight_room_creations: dict[tuple[int, str], asyncio.Future[_RoomCreationOutcome]] = {}


def _normalize_submission_id(raw_value: object) -> str | None:
    value = str(raw_value or "").strip()
    if not value:
        return None
    if len(value) <= 128:
        return value
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


async def require_setup_access(request: Request) -> None:
    raw_event_id = request.query_params.get("eventId") or request.query_params.get("event_id")
    event_id: int | None = int(raw_event_id) if raw_event_id and raw_event_id.isdigit() else None
    if event_id is None and request.method.upper() == "POST":
        content_type = request.headers.get("content-type", "").lower()
        if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()
            raw_form_id = form.get("event_id") or form.get("eventId")
            if raw_form_id and str(raw_form_id).isdigit():
                event_id = int(raw_form_id)

    async with get_session() as session:
        principal = await resolve_request_principal(request, session)
        if principal["user"] is None:
            if "application/json" in request.headers.get("accept", "") or request.url.path.startswith("/api/"):
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
            raise RedirectRequired(f"/login?next={request.url.path}")

        if event_id is not None:
            if not principal.get("is_admin") and event_id not in principal.get("owned_event_ids", set()):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Event owner access required.")
        else:
            if not principal.get("is_admin"):
                if principal.get("hosting_revoked_at") is not None:
                    if "application/json" in request.headers.get("accept", "") or request.url.path.startswith("/api/"):
                        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Hosting access revoked.")
                    raise RedirectRequired("/account?error=hosting_revoked")
                if not principal.get("can_host"):
                    if "application/json" in request.headers.get("accept", "") or request.url.path.startswith("/api/"):
                        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Hosting access required.")
                    raise RedirectRequired("/account?error=hosting_access_required")


@router.get("/admin/setup", dependencies=[Depends(require_setup_access)])
async def admin_setup_start(
    request: Request,
    event_id: int | None = Query(None, alias="eventId"),
    return_to: str | None = Query(None),
):
    if event_id is None:
        raw_id = request.query_params.get("event_id")
        if raw_id and raw_id.isdigit():
            event_id = int(raw_id)

    event = None
    if event_id is not None:
        async with get_session() as session:
            event = await get_event_by_id(session, event_id)
            if event is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found.")

    admin_flags = await get_access_flags(request, event_id=event_id)
    if not getattr(request.state, "is_workspace", False) and not admin_flags.get("is_admin"):
        target_path = "/workspace/setup"
        if request.url.query:
            target_path += f"?{request.url.query}"
        return safe_redirect(target_path)

    sanitized_return_to = _sanitize_setup_return_to(return_to, event_id)
    context = {
        **admin_flags,
        "event": event,
        "display_name": event.display_name if event else "",
        "slug": event.slug if event else "",
        "return_to": sanitized_return_to or "",
    }
    return templates.TemplateResponse(request=request, name="admin/wizard_event.html", context=context)


@router.post("/admin/setup", dependencies=[Depends(require_setup_access), Depends(require_admin_csrf)])
async def admin_setup_create_event(
    request: Request,
    event_id_query: int | None = Query(None, alias="eventId"),
):
    form = await request.form()
    raw_event_id = form.get("event_id") or form.get("eventId") or request.query_params.get("event_id")
    event_id = event_id_query
    if event_id is None and raw_event_id and str(raw_event_id).isdigit():
        event_id = int(raw_event_id)

    raw_return_to = str(form.get("return_to", "")).strip() or str(request.query_params.get("return_to", "")).strip()
    sanitized_return_to = _sanitize_setup_return_to(raw_return_to, event_id)
    display_name = form.get("display_name", "").strip()
    raw_slug = form.get("slug", "").strip()
    original_display_name = form.get("original_display_name")

    admin_flags = await get_access_flags(request, event_id=event_id)

    async with get_session() as session:
        principal = await resolve_request_principal(request, session)
        if principal["user"] is None:
            if "application/json" in request.headers.get("accept", "") or request.url.path.startswith("/api/"):
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
            raise RedirectRequired(f"/login?next={request.url.path}")

        event = None
        if event_id is not None:
            if not principal.get("is_admin") and event_id not in principal.get("owned_event_ids", set()):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Event owner access required.")
            event = await get_event_by_id(session, event_id)
            if event is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found.")
        else:
            if not principal.get("is_admin"):
                if principal.get("hosting_revoked_at") is not None:
                    if "application/json" in request.headers.get("accept", "") or request.url.path.startswith("/api/"):
                        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Hosting access revoked.")
                    raise RedirectRequired("/account?error=hosting_revoked")
                if not principal.get("can_host"):
                    if "application/json" in request.headers.get("accept", "") or request.url.path.startswith("/api/"):
                        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Hosting access required.")
                    raise RedirectRequired("/account?error=hosting_access_required")

    if not display_name:
        return templates.TemplateResponse(
            request=request,
            name="admin/wizard_event.html",
            context={
                "error": "Please enter an event name.",
                "display_name": display_name,
                "slug": event.slug if event else raw_slug,
                "event": event,
                "return_to": sanitized_return_to or "",
                **admin_flags,
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if event_id is not None and event is not None:
        if raw_slug and raw_slug != event.slug:
            return templates.TemplateResponse(
                request=request,
                name="admin/wizard_event.html",
                context={
                    "error": "The URL slug cannot be changed once the event is created.",
                    "display_name": display_name,
                    "slug": event.slug,
                    "event": event,
                    "return_to": sanitized_return_to or "",
                    **admin_flags,
                },
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        slug = event.slug
    else:
        candidate = raw_slug or _slugify(display_name)
        try:
            slug = validate_event_slug(candidate)
        except ValueError:
            return templates.TemplateResponse(
                request=request,
                name="admin/wizard_event.html",
                context={
                    "error": "That URL slug isn't valid. Use lowercase letters, numbers and hyphens.",
                    "display_name": display_name,
                    "slug": candidate,
                    "event": None,
                    "return_to": sanitized_return_to or "",
                    **admin_flags,
                },
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    async with get_session() as session:
        if event_id is not None:
            try:
                await update_event(
                    session,
                    event_id=event_id,
                    display_name=display_name,
                    slug=slug,
                    expected_display_name=original_display_name,
                )
                target_id = event_id
            except ValueError as exc:
                return templates.TemplateResponse(
                    request=request,
                    name="admin/wizard_event.html",
                    context={
                        "error": str(exc),
                        "display_name": display_name,
                        "slug": slug,
                        "event": event,
                        "return_to": sanitized_return_to or "",
                        **admin_flags,
                    },
                    status_code=status.HTTP_409_CONFLICT,
                )
        else:
            existing = await get_event_by_slug_any(session, slug)
            if existing is not None:
                return templates.TemplateResponse(
                    request=request,
                    name="admin/wizard_event.html",
                    context={
                        "error": f"That URL slug is already taken. An event with the slug '{slug}' already exists. Please choose another.",
                        "display_name": display_name,
                        "slug": slug,
                        "event": None,
                        "return_to": sanitized_return_to or "",
                        **admin_flags,
                    },
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            client_ip = get_client_ip(request)
            if not check_rate_limit("event_create", client_ip, max_requests=10, window_seconds=60):
                return templates.TemplateResponse(
                    request=request,
                    name="admin/wizard_event.html",
                    context={
                        "error": "Rate limit exceeded. Please wait a moment before creating another event.",
                        "display_name": display_name,
                        "slug": slug,
                        "event": None,
                        "return_to": sanitized_return_to or "",
                        **admin_flags,
                    },
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                )

            try:
                new_event = await create_event_with_owner(
                    session,
                    slug=slug,
                    display_name=display_name,
                    owner_user_id=principal["user_id"],
                )
                target_id = new_event.id
            except IntegrityError:
                await session.rollback()
                return templates.TemplateResponse(
                    request=request,
                    name="admin/wizard_event.html",
                    context={
                        "error": f"That URL slug is already taken. An event with the slug '{slug}' already exists. Please choose another.",
                        "display_name": display_name,
                        "slug": slug,
                        "event": None,
                        "return_to": sanitized_return_to or "",
                        **admin_flags,
                    },
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

    default_target = management_url(request, f"events/{target_id}/setup/rooms")
    valid_return = _sanitize_setup_return_to(sanitized_return_to, target_id)
    redirect_target = valid_return if valid_return else default_target
    return safe_redirect(
        url=redirect_target,
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _live_booth_codes(event_slug: str, room_id: int, codes: Iterable[str]) -> frozenset[str]:
    live = set()
    for code in codes:
        mem_booth = booths.get_booth_sync(make_booth_id(event_slug, room_id, code))
        if mem_booth is not None and mem_booth.ingest_status == "connected":
            live.add(code)
    return frozenset(live)


async def _room_summaries(session: AsyncSession, event: Event, rooms: Sequence[Room]) -> dict[int, RoomSummary]:
    catalog = engine_catalog(event)
    return {room.id: summarize(room, await load_snapshot(session, room, catalog)) for room in rooms}


@router.get("/admin/events/{event_id}/setup/rooms", dependencies=[Depends(require_event_owner)])
async def admin_setup_rooms(request: Request, event_id: int):
    admin_flags = await get_access_flags(request, event_id=event_id)
    clear_token = None
    raw_query_token = request.query_params.get("clear_token")
    if raw_query_token:
        sanitized = _sanitize_draft_token(raw_query_token)
        if sanitized:
            clear_token = sanitized

    if clear_token is None:
        cookie_token = request.cookies.get("room_created_token") or request.cookies.get("room_created") or ""
        if cookie_token:
            parts = cookie_token.split(":", 1)
            if parts[0] == str(event_id):
                clear_token = parts[1] if len(parts) > 1 else ""

    room_created = clear_token is not None
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        rooms = await list_rooms_for_event(session, event_id)
        summaries = await _room_summaries(session, event, rooms)
    response = templates.TemplateResponse(
        request=request,
        name="admin/wizard_rooms.html",
        context={
            "event": event,
            "rooms": rooms,
            "summaries": summaries,
            "room_created": room_created,
            "clear_token": clear_token or "",
            **admin_flags,
        },
    )
    if room_created:
        response.delete_cookie("room_created_token", path="/")
        response.delete_cookie("room_created", path="/")
    return response


@router.post(
    "/admin/events/{event_id}/setup/rooms", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_setup_add_room(request: Request, event_id: int):
    # Compatibility for forms opened before room setup was consolidated.
    form = await request.form()
    display_name = form.get("display_name", "").strip()
    if display_name:
        async with get_session() as session:
            ev = await get_event_by_id(session, event_id)
            room = await create_room(session, event_id=event_id, display_name=display_name)
            if ev:
                room.jitsi_url = default_jitsi_url(ev.slug, room.id, display_name)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/setup/rooms"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/setup/booths", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_setup_add_booth(request: Request, event_id: int):
    """Add a booth to a room during event setup."""
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
    form = await request.form()
    room_id_str = form.get("room_id", "").strip()
    language_code = form.get("language_code", "").strip().lower()
    language_name = form.get("language_name", "").strip()
    error = None
    room = None
    room_id = None
    if not room_id_str:
        error = "room_required"
    else:
        try:
            room_id = int(room_id_str)
        except ValueError:
            room_id = None
        # Keep the id inside a 32-bit SQL integer before it reaches the database.
        if room_id is not None and 0 < room_id <= 2**31 - 1:
            async with get_session() as session:
                room = await get_room_by_id(session, room_id)
        else:
            room_id = None
        if room is None or room.event_id != event_id:
            # A malformed or foreign room must be reported, not silently ignored.
            room_id_str = ""
            error = "room_not_found"
    if error is None and not language_code:
        error = "language_required"
    if error is None:
        if not language_name:
            lang = pycountry.languages.get(alpha_2=language_code)
            language_name = lang.name if lang else language_code.upper()
        try:
            created = await _create_booth_unless_duplicate(
                event_id=event_id,
                room_id=room.id,
                language_code=language_code,
                language_name=language_name,
            )
            if not created:
                error = "duplicate_language"
        except (ValueError, SQLAlchemyError) as e:
            logger.warning("Error creating booth in setup wizard: %s", e)
            error = "booth_create_failed"

    query = {}
    if room_id_str:
        query["room_id"] = room_id_str
    if error:
        query["error"] = error
    redirect_url = management_url(request, f"events/{event_id}/setup/rooms")
    if query:
        redirect_url += f"?{urllib.parse.urlencode(query)}"

    return safe_redirect(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/admin/events/{event_id}/setup/booths", dependencies=[Depends(require_event_owner)])
async def admin_setup_booths(request: Request, event_id: int):
    """Booths are now chosen inside each room's setup; old links land on the Rooms step."""
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/setup/rooms"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _room_setup_response(
    request: Request,
    *,
    event: Event,
    room: Room | None,
    plan: RoomPlan,
    catalog: EngineCatalog,
    admin_flags: dict,
    errors: Sequence[str] = (),
    booth_codes: Sequence[str] = (),
    live_codes: frozenset[str] = frozenset(),
    from_setup: bool = False,
    submission_id: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> Response:
    chosen = [code for code, _ in plan.languages]
    chip_codes = list(dict.fromkeys([code for code, _ in ROOM_COMMON_LANGUAGES] + chosen))
    if not submission_id:
        submission_id = uuid.uuid4().hex
    return templates.TemplateResponse(
        request=request,
        name="admin/room_setup.html",
        context={
            "event": event,
            "room": room,
            "plan": plan,
            "catalog": catalog,
            "errors": errors,
            "chip_languages": [(code, room_language_name(code)) for code in chip_codes],
            "all_languages": ROOM_ALL_LANGUAGES,
            "common_languages": ROOM_COMMON_LANGUAGES,
            "common_codes": [code for code, _ in ROOM_COMMON_LANGUAGES],
            "language_name": room_language_name,
            "delivery_labels": ROOM_DELIVERY_LABELS,
            "delivery_hints": ROOM_DELIVERY_HINTS,
            "delivery_explanations": ROOM_DELIVERY_EXPLANATIONS,
            "booth_codes": list(booth_codes),
            "live_codes": sorted(live_codes),
            "from_setup": from_setup,
            "submission_id": submission_id,
            **admin_flags,
        },
        status_code=status_code,
    )


@router.get("/admin/events/{event_id}/rooms/new", dependencies=[Depends(require_event_owner)])
async def admin_room_setup_new(request: Request, event_id: int, source: str | None = Query(None, alias="from")):
    admin_flags = await get_access_flags(request, event_id=event_id)
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
    catalog = engine_catalog(event)
    return _room_setup_response(
        request,
        event=event,
        room=None,
        plan=blank_plan(catalog),
        catalog=catalog,
        admin_flags=admin_flags,
        from_setup=source == "setup",
    )


_SAFE_DRAFT_TOKEN_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _clean_token_chars(token: str | None) -> str:
    if not token or not isinstance(token, str):
        return ""
    token = token.strip()
    if not (1 <= len(token) <= 64):
        return ""
    cleaned = []
    for ch in token:
        code = ord(ch)
        if (48 <= code <= 57) or (65 <= code <= 90) or (97 <= code <= 122) or code in (45, 95):
            cleaned.append(chr(code))
        else:
            return ""
    return "".join(cleaned)


def _clean_numeric_id(val: int | str | None) -> str:
    if val is None:
        return ""
    try:
        num = int(val)
        if num <= 0:
            return ""
    except (ValueError, TypeError):
        return ""
    cleaned = []
    for ch in str(num):
        code = ord(ch)
        if 48 <= code <= 57:
            cleaned.append(chr(code))
        else:
            return ""
    return "".join(cleaned)


def _sanitize_draft_token(raw_token: str | None) -> str:
    return _clean_token_chars(raw_token)


def _room_creation_success_response(
    request: Request,
    event_id: int,
    room_id: int,
    from_setup: bool,
    setup_draft_token: str | None = None,
) -> Response:
    sanitized_token = _sanitize_draft_token(setup_draft_token)
    if from_setup:
        target = f"events/{event_id}/setup/rooms"
        if sanitized_token:
            target += f"?clear_token={urllib.parse.quote(sanitized_token, safe='')}"
    else:
        target = f"events/{event_id}/rooms/{room_id}/?created=1"

    response = safe_redirect(url=management_url(request, target), status_code=status.HTTP_303_SEE_OTHER)
    if from_setup:
        safe_event_id = _clean_numeric_id(event_id)
        clean_token = _clean_token_chars(sanitized_token)
        cookie_val = f"{safe_event_id}:{clean_token}" if clean_token else safe_event_id
        if safe_event_id:
            response.set_cookie("room_created_token", cookie_val, max_age=60, path="/", httponly=False, samesite="lax")
            response.set_cookie("room_created", safe_event_id, max_age=60, path="/", httponly=False, samesite="lax")
    return response


@router.post(
    "/admin/events/{event_id}/rooms/new", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_room_setup_create(request: Request, event_id: int):
    if not verify_same_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin.")
    form = await request.form()
    from_setup = form.get("from") == "setup"
    submission_id = _normalize_submission_id(form.get("submission_id"))
    setup_draft_token = _sanitize_draft_token(form.get("setup_draft_token"))

    claim_key = (event_id, submission_id) if submission_id else None
    if claim_key:
        in_flight_fut = _in_flight_room_creations.get(claim_key)
        if in_flight_fut is not None:
            outcome = await asyncio.shield(in_flight_fut)
            if outcome.is_success:
                return _room_creation_success_response(
                    request,
                    event_id=event_id,
                    room_id=outcome.room_id,
                    from_setup=from_setup,
                    setup_draft_token=setup_draft_token,
                )
            admin_flags = await get_access_flags(request, event_id=event_id)
            return _room_setup_response(
                request,
                event=outcome.event,
                room=None,
                plan=outcome.plan,
                catalog=outcome.catalog,
                admin_flags=admin_flags,
                errors=outcome.errors,
                from_setup=from_setup,
                submission_id=submission_id,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    fut = None
    if claim_key:
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        _in_flight_room_creations[claim_key] = fut

    try:
        room_id: int | None = None
        validation_outcome: _RoomCreationOutcome | None = None
        try:
            async with get_session() as session:
                event = await get_event_by_id(session, event_id)
                if event is None:
                    raise HTTPException(status_code=404, detail="Event not found.")
                if submission_id is not None:
                    existing_room = await get_room_by_submission_id(session, event_id, submission_id)
                    if existing_room is not None:
                        room_id = existing_room.id
                if room_id is None:
                    catalog = engine_catalog(event)
                    plan, errors = parse_plan(form, catalog)
                    if errors:
                        validation_outcome = _RoomCreationOutcome(
                            event=event,
                            plan=plan,
                            catalog=catalog,
                            errors=errors,
                        )
                    else:
                        room = await create_room(
                            session,
                            event_id=event_id,
                            display_name=plan.display_name,
                            submission_id=submission_id,
                        )
                        # The meeting is named after the room's id, which exists only now.
                        room.jitsi_url = default_jitsi_url(event.slug, room.id, plan.display_name)
                        await apply_plan(session, event, room, plan, catalog)
                        room_id = room.id
        except IntegrityError:
            if submission_id is None:
                raise
            async with get_session() as lookup_session:
                existing_room = await get_room_by_submission_id(lookup_session, event_id, submission_id)
            if existing_room is None:
                raise
            room_id = existing_room.id

        if validation_outcome is not None:
            if fut and not fut.done():
                fut.set_result(validation_outcome)
            admin_flags = await get_access_flags(request, event_id=event_id)
            return _room_setup_response(
                request,
                event=validation_outcome.event,
                room=None,
                plan=validation_outcome.plan,
                catalog=validation_outcome.catalog,
                admin_flags=admin_flags,
                errors=validation_outcome.errors,
                from_setup=from_setup,
                submission_id=submission_id,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        if room_id is None:
            raise RuntimeError("Room creation completed without a room ID.")

        if fut and not fut.done():
            fut.set_result(_RoomCreationOutcome(room_id=room_id))

    except BaseException as exc:
        if fut and not fut.done():
            fut.set_exception(exc)
        raise
    finally:
        if claim_key:
            _in_flight_room_creations.pop(claim_key, None)

    return _room_creation_success_response(
        request,
        event_id=event_id,
        room_id=room_id,
        from_setup=from_setup,
        setup_draft_token=setup_draft_token,
    )


@router.get("/admin/events/{event_id}/rooms/{room_id}/setup", dependencies=[Depends(require_event_owner)])
async def admin_room_setup_edit(request: Request, event_id: int, room_id: int):
    source = request.query_params.get("from")
    admin_flags = await get_access_flags(request, event_id=event_id, room_id=room_id)
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await room_in_event(session, event_id, room_id)
        catalog = engine_catalog(event, room=room)
        snapshot = await load_snapshot(session, room, catalog)
    live = _live_booth_codes(event.slug, room_id, snapshot.booth_codes)
    return _room_setup_response(
        request,
        event=event,
        room=room,
        plan=snapshot.plan,
        catalog=catalog,
        admin_flags=admin_flags,
        booth_codes=snapshot.booth_codes,
        live_codes=live,
        from_setup=source == "setup",
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/setup",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_room_setup_save(request: Request, event_id: int, room_id: int):
    if not verify_same_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin.")
    form = await request.form()
    from_setup = form.get("from") == "setup"
    async with room_lock(room_id), get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await room_in_event(session, event_id, room_id)
        catalog = engine_catalog(event, room=room)
        booth_codes = [b.language_code for b in await list_booths_for_room(session, room_id)]
        plan, errors = parse_plan(form, catalog, existing_booth_codes=booth_codes)
        live = _live_booth_codes(event.slug, room_id, booth_codes)
        if errors:
            admin_flags = await get_access_flags(request, event_id=event_id, room_id=room_id)
            return _room_setup_response(
                request,
                event=event,
                room=room,
                plan=plan,
                catalog=catalog,
                admin_flags=admin_flags,
                errors=errors,
                booth_codes=booth_codes,
                live_codes=live,
                from_setup=from_setup,
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        result = await apply_plan(session, event, room, plan, catalog, live_booth_codes=live)
    # The session has committed: drop the old voice settings so AI text languages stop speaking now.
    invalidate_tts_config(room_id)
    await end_deleted_booths((event.slug, room_id, code) for code in result.removed_booths)
    query = {"updated": "1"}
    if result.kept_live_booths:
        query["kept_live"] = ",".join(result.kept_live_booths)
    target = (
        f"events/{event_id}/setup/rooms"
        if from_setup
        else f"events/{event_id}/rooms/{room_id}/?{urllib.parse.urlencode(query)}"
    )
    return safe_redirect(
        url=management_url(request, target),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/admin/events/{event_id}/setup/invite", dependencies=[Depends(require_event_owner)])
async def admin_setup_invite(request: Request, event_id: int, success: str | None = None, error: str | None = None):
    admin_flags = await get_access_flags(request, event_id=event_id)
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        if not event.listener_join_code:
            event.listener_join_code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))
            await session.flush()
        memberships = await list_memberships_for_event(session, event_id)
    return templates.TemplateResponse(
        request=request,
        name="admin/wizard_invite.html",
        context={
            "event": event,
            "memberships": memberships,
            "success": success,
            "error": error,
            "public_base_url": settings.public_base_url,
            **admin_flags,
        },
    )


@router.post(
    "/admin/events/{event_id}/setup/invite", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_setup_add_invite(request: Request, event_id: int):
    form = await request.form()
    email = form.get("email", "").strip()
    role = form.get("role", EVENT_OWNER).strip() or EVENT_OWNER
    if role and assignment_error(role, "event"):
        return invalid_role_redirect(request, f"events/{event_id}/setup/invite", role)
    if email and not (email := clean_email(email)):
        return invalid_email_redirect(request, f"events/{event_id}/setup/invite")
    if email:
        async with get_session() as session:
            user = await get_user_by_email(session, email)
            if not user:
                user = await create_user(session, email=email, display_name=email.split("@")[0], email_verified=False)
            try:
                await set_event_membership(session, user_id=user.id, event_id=event_id, role=role)
            except ValueError:
                return safe_redirect(
                    url=management_url(
                        request, f"events/{event_id}/setup/invite?error=invalid_role&role={urllib.parse.quote(role)}"
                    ),
                    status_code=status.HTTP_303_SEE_OTHER,
                )
            event = await get_event_by_id(session, event_id)
            if event:
                try:
                    await _send_admin_invite(session, user, role, f"event {event.display_name}", MY_EVENTS_URL)
                except Exception as e:
                    logger.warning(f"Failed to send setup invite email to {email}: {e}")
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/setup/invite?success=invite_sent"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/regenerate_join_code/",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_regenerate_join_code(request: Request, event_id: int):
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        event.listener_join_code = "".join((secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6)))
        await session.flush()
    return safe_redirect(url=management_url(request, f"events/{event_id}/"), status_code=status.HTTP_303_SEE_OTHER)


@router.get("/admin/events/{event_id}/", dependencies=[Depends(require_owner_or_coordinator)])
async def admin_event_detail(request: Request, event_id: int):
    admin_flags = await get_access_flags(request, event_id=event_id)
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        rooms = await list_rooms_for_event(session, event_id, limit=None)
        db_booths = await list_booths_for_event(session, event_id, limit=None)
        summaries = await _room_summaries(session, event, rooms)
        connected_apps = await list_connected_apps(session, event_id) if admin_flags.get("is_event_owner") else []
    # Keep each room's booths together, in the same order as the Rooms list.
    room_order = {room.id: index for index, room in enumerate(rooms)}
    db_booths.sort(key=lambda b: (room_order.get(b.room_id, len(room_order)), b.language_code))
    booth_statuses = []
    for b in db_booths:
        bid = make_booth_id(event.slug, b.room_id, b.language_code)
        mem_booth = booths.get_booth_sync(bid)
        is_live = mem_booth is not None and mem_booth.ingest_status == "connected"
        booth_statuses.append({"db": b, "booth_id": bid, "is_live": is_live})
    raw_setup_finished = request.query_params.get("setup_finished")
    if raw_setup_finished in {"1", "true", "yes"}:
        remaining_params = dict(request.query_params)
        remaining_params.pop("setup_finished", None)
        target = management_url(request, f"events/{event_id}/")
        if remaining_params:
            target += f"?{urllib.parse.urlencode(remaining_params)}"
        response = safe_redirect(url=target, status_code=status.HTTP_303_SEE_OTHER)
        safe_event_id = _clean_numeric_id(event_id)
        if safe_event_id:
            response.set_cookie(
                "setup_finished",
                safe_event_id,
                max_age=60,
                path="/",
                httponly=False,
                samesite="lax",
            )
        return response

    setup_finished_cookie = request.cookies.get("setup_finished")
    setup_finished = setup_finished_cookie == str(event_id)
    response = templates.TemplateResponse(
        request=request,
        name="admin/event_detail.html",
        context={
            "event": event,
            "rooms": rooms,
            "summaries": summaries,
            "booths": booth_statuses,
            "setup_finished": setup_finished,
            "live_count": sum((1 for bs in booth_statuses if bs["is_live"])),
            "connected_apps": connected_apps,
            **admin_flags,
        },
    )
    if setup_finished:
        response.delete_cookie("setup_finished", path="/", samesite="lax")
    return response


@router.post(
    "/admin/events/{event_id}/apps/{client_id}/disconnect",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_disconnect_app(request: Request, event_id: int, client_id: int):
    """End an app's access to the event. Going back to the page is right even if it was already disconnected."""
    async with get_session() as session:
        await disconnect_app(session, event_id, client_id)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/#connected-apps"), status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/admin/events/{event_id}/caption-overlays/", dependencies=[Depends(require_event_owner)])
async def admin_event_caption_overlays(request: Request, event_id: int):
    admin_flags = await get_access_flags(request, event_id=event_id)
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        rooms = await list_rooms_for_event(session, event_id, limit=None)
        db_booths = await list_booths_for_event(session, event_id, limit=None)
    return templates.TemplateResponse(
        request=request,
        name="admin/caption_overlays.html",
        context={
            "event": event,
            "rooms": rooms,
            "overlay_channels": overlay_channels(rooms, db_booths),
            **admin_flags,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/events/{event_id}/api-settings/", dependencies=[Depends(require_event_owner)])
async def admin_event_api_settings_get(request: Request, event_id: int):
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
    admin_flags = await get_access_flags(request, event_id=event_id)
    return templates.TemplateResponse(
        request=request,
        name="admin/api_settings.html",
        context={
            "event": event,
            "analysis_providers": ANALYSIS_PROVIDER_LABELS,
            "analysis_defaults": ANALYSIS_DEFAULT_MODELS,
            "analysis_auto_min_lines": settings.meeting_analysis_auto_min_lines,
            **admin_flags,
        },
    )


@router.post(
    "/admin/events/{event_id}/api-settings", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_event_api_settings_post(
    request: Request,
    event_id: int,
    transcription_api_enabled: bool | None = Form(False),
    openai_api_key: str | None = Form(None),
    deepgram_api_key: str | None = Form(None),
    nvidia_api_key: str | None = Form(None),
    elevenlabs_api_key: str | None = Form(None),
    atlascloud_api_key: str | None = Form(None),
    clear_openai_api_key: bool | None = Form(False),
    clear_deepgram_api_key: bool | None = Form(False),
    clear_nvidia_api_key: bool | None = Form(False),
    clear_elevenlabs_api_key: bool | None = Form(False),
    clear_atlascloud_api_key: bool | None = Form(False),
    translation_openai_api_key: str | None = Form(None),
    openrouter_api_key: str | None = Form(None),
    gemini_api_key: str | None = Form(None),
    anthropic_api_key: str | None = Form(None),
    groq_api_key: str | None = Form(None),
    clear_translation_openai_api_key: bool | None = Form(False),
    clear_openrouter_api_key: bool | None = Form(False),
    clear_gemini_api_key: bool | None = Form(False),
    clear_anthropic_api_key: bool | None = Form(False),
    clear_groq_api_key: bool | None = Form(False),
    meeting_analysis_enabled: bool | None = Form(False),
    meeting_analysis_auto: bool | None = Form(False),
    meeting_analysis_provider: str | None = Form(None),
):
    form = await request.form()
    meeting_analysis_model = form.get("meeting_analysis_model")
    if meeting_analysis_model is not None:
        meeting_analysis_model = str(meeting_analysis_model).strip()
    if meeting_analysis_provider is not None and meeting_analysis_provider not in ANALYSIS_PROVIDER_LABELS:
        raise HTTPException(status_code=400, detail="Unknown meeting report service.")
    if meeting_analysis_model is not None and len(meeting_analysis_model) > ANALYSIS_MAX_MODEL_LENGTH:
        raise HTTPException(status_code=400, detail="The meeting report model name is too long.")
    if meeting_analysis_model and not _ANALYSIS_MODEL_RE.fullmatch(meeting_analysis_model):
        raise HTTPException(status_code=400, detail="The meeting report model name has characters a model name can't have.")
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        event.transcription_api_enabled = bool(transcription_api_enabled)
        event.meeting_analysis_enabled = bool(meeting_analysis_enabled)
        event.meeting_analysis_auto = bool(meeting_analysis_auto)
        if meeting_analysis_provider is not None:
            event.meeting_analysis_provider = meeting_analysis_provider
        if meeting_analysis_model is not None:
            event.meeting_analysis_model = meeting_analysis_model
        try:
            _apply_api_key_updates(
                event,
                (
                    ("encrypted_openai_api_key", openai_api_key, clear_openai_api_key),
                    ("encrypted_deepgram_api_key", deepgram_api_key, clear_deepgram_api_key),
                    ("encrypted_nvidia_api_key", nvidia_api_key, clear_nvidia_api_key),
                    ("encrypted_elevenlabs_api_key", elevenlabs_api_key, clear_elevenlabs_api_key),
                    ("encrypted_atlascloud_api_key", atlascloud_api_key, clear_atlascloud_api_key),
                    (
                        "encrypted_translation_openai_api_key",
                        translation_openai_api_key,
                        clear_translation_openai_api_key,
                    ),
                    ("encrypted_openrouter_api_key", openrouter_api_key, clear_openrouter_api_key),
                    ("encrypted_gemini_api_key", gemini_api_key, clear_gemini_api_key),
                    ("encrypted_anthropic_api_key", anthropic_api_key, clear_anthropic_api_key),
                    ("encrypted_groq_api_key", groq_api_key, clear_groq_api_key),
                ),
            )
        except (ValueError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=f"API Key encryption failed: {e}")
        await session.flush()
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/api-settings/"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/delete", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_delete_event(request: Request, event_id: int):
    """Delete an event by ID, returning 404 if missing or redirecting with an error alert on database failure."""
    try:
        async with get_session() as session:
            deleted_booths = await _booth_keys(session, event_id=event_id)
            await revoke_booths_for_deleted_entity(session, level="event", target_id=event_id)
            deleted = await delete_event(session, event_id)
            if not deleted:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found.")
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error(f"Failed to delete event {event_id}: {e}")
        return safe_redirect(
            url=management_url(request, "events/?error=delete_failed"),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    await end_deleted_booths(deleted_booths)
    return safe_redirect(url=management_url(request, "events/"), status_code=status.HTTP_303_SEE_OTHER)


@router.get("/admin/events/{event_id}/rooms/", dependencies=[Depends(require_owner_or_coordinator)])
async def admin_room_list(request: Request, event_id: int, search: str | None = Query(None)):
    search_q = (search or "").strip()
    search_val = search_q if search_q else None
    admin_flags = await get_access_flags(request, event_id=event_id)
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        rooms = await list_rooms_for_event(session, event_id, search=search_val)
        room_data = [{"room": room} for room in rooms]
        summaries = await _room_summaries(session, event, rooms)
    return templates.TemplateResponse(
        request=request,
        name="admin/room_list.html",
        context={
            "event": event,
            "room_data": room_data,
            "summaries": summaries,
            "search": search_val or "",
            **admin_flags,
        },
    )


@router.post(
    "/admin/events/{event_id}/rooms/", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_create_room(request: Request, event_id: int):
    form = await request.form()
    display_name = form.get("display_name", "").strip()
    if not display_name:
        return safe_redirect(
            url=management_url(request, f"events/{event_id}/rooms/"),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    async with get_session() as session:
        ev = await get_event_by_id(session, event_id)
        room = await create_room(session, event_id=event_id, display_name=display_name)
        if ev:
            room.jitsi_url = default_jitsi_url(ev.slug, room.id, display_name)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/"), status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/admin/events/by-slug/{event_slug}/rooms/{room_id}/")
@router.get("/admin/events/by-slug/{event_slug}/rooms/{room_id}")
@router.get("/workspace/events/by-slug/{event_slug}/rooms/{room_id}/")
@router.get("/workspace/events/by-slug/{event_slug}/rooms/{room_id}")
async def admin_redirect_room_by_slug(request: Request, event_slug: str, room_id: str, id_type: str | None = None):
    """Redirect by-slug room URL to canonical workspace room page."""
    from fastapi import HTTPException
    from sqlalchemy import select

    from portal.database import get_session
    from portal.models import Event, Room

    lookup_type = id_type or request.query_params.get("by") or request.query_params.get("type")

    async with get_session() as session:
        event = (await session.execute(select(Event).where(Event.slug == event_slug))).scalars().first()
        if not event:
            event = (await session.execute(select(Event).where(Event.display_name == event_slug))).scalars().first()
        if not event:
            raise HTTPException(status_code=404, detail="Event not found")

        room = None
        if lookup_type in ("eventyay", "external"):
            room = (
                (
                    await session.execute(
                        select(Room).where(Room.eventyay_room_id == str(room_id), Room.event_id == event.id)
                    )
                )
                .scalars()
                .first()
            )
        elif lookup_type in ("id", "internal", "pk"):
            if room_id.isdigit():
                room = (
                    (await session.execute(select(Room).where(Room.id == int(room_id), Room.event_id == event.id)))
                    .scalars()
                    .first()
                )
        else:
            # Disambiguate when no explicit lookup type is provided
            if not room_id.isdigit():
                room = (
                    (
                        await session.execute(
                            select(Room).where(Room.eventyay_room_id == str(room_id), Room.event_id == event.id)
                        )
                    )
                    .scalars()
                    .first()
                )
            else:
                internal_room = (
                    (await session.execute(select(Room).where(Room.id == int(room_id), Room.event_id == event.id)))
                    .scalars()
                    .first()
                )
                ext_room = (
                    (
                        await session.execute(
                            select(Room).where(Room.eventyay_room_id == str(room_id), Room.event_id == event.id)
                        )
                    )
                    .scalars()
                    .first()
                )
                room = internal_room or ext_room

        target_room_id = room.id if room else room_id
        return safe_redirect(
            url=f"/workspace/events/{event.id}/rooms/{target_room_id}/",
            status_code=status.HTTP_303_SEE_OTHER,
        )


@router.get("/admin/events/by-slug/{event_slug}/rooms/by-eventyay/{eventyay_room_id}/")
@router.get("/admin/events/by-slug/{event_slug}/rooms/by-eventyay/{eventyay_room_id}")
@router.get("/workspace/events/by-slug/{event_slug}/rooms/by-eventyay/{eventyay_room_id}/")
@router.get("/workspace/events/by-slug/{event_slug}/rooms/by-eventyay/{eventyay_room_id}")
async def admin_redirect_room_by_eventyay_id(request: Request, event_slug: str, eventyay_room_id: str):
    """Redirect unambiguous eventyay external room ID to canonical workspace room page."""
    return await admin_redirect_room_by_slug(request, event_slug, eventyay_room_id, id_type="eventyay")


@router.get("/admin/events/{event_id}/rooms/{room_id}/", dependencies=[Depends(require_owner_or_coordinator)])
async def admin_room_detail(request: Request, event_id: int, room_id: int):
    """Render room settings and any translation validation error."""
    admin_flags = await get_access_flags(request, event_id=event_id, room_id=room_id)
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await get_room_by_id(session, room_id)
        if room is None or room.event_id != event_id:
            raise HTTPException(status_code=404, detail="Room not found.")
        db_booths = await list_booths_for_room(session, room_id)
        catalog = engine_catalog(event)
        snapshot = await load_snapshot(session, room, catalog)
        vocabulary_entries = list(
            await session.scalars(
                select(AIVocabularyEntry)
                .where(AIVocabularyEntry.event_id == event_id, AIVocabularyEntry.room_id == room_id)
                .order_by(AIVocabularyEntry.priority.desc(), AIVocabularyEntry.source_term)
            )
        )
    booth_statuses = []
    for b in db_booths:
        bid = make_booth_id(event.slug, b.room_id, b.language_code)
        mem_booth = booths.get_booth_sync(bid)
        is_live = mem_booth is not None and mem_booth.ingest_status == "connected"
        booth_statuses.append({"db": b, "booth_id": bid, "is_live": is_live})
    clean_name = re.sub("[^a-zA-Z0-9]+", "", room.display_name)
    room_id_str = f"Voxbento-{event.slug}-{clean_name}"
    fallback_jitsi_url = _make_jitsi_url(settings.effective_jitsi_base_url, room_id_str)
    async with get_session() as session:
        memberships = await list_memberships_for_room(session, room_id)
    kept_live = [
        room_language_name(code) for code in request.query_params.get("kept_live", "").split(",") if code.strip()
    ]
    return templates.TemplateResponse(
        request=request,
        name="admin/room_detail.html",
        context={
            "event": event,
            "room": room,
            "booths": booth_statuses,
            "summary": summarize(room, snapshot),
            "booths_by_code": {bs["db"].language_code: bs for bs in booth_statuses},
            "overlay_urls": {
                ch.code: _overlay_url(event, room.id, ch.code) for ch in overlay_channels([room], db_booths)
            },
            "room_overlay_channels": overlay_channels([room], db_booths),
            "floor_overlay_url": _overlay_url(event, room.id, "floor") if room.has_floor_captions else None,
            "error_notice": getattr(request.state, "translation_error", None)
            or (INVALID_EMAIL if request.query_params.get("error") == "invalid_email" else None),
            "just_created": request.query_params.get("created") == "1",
            "just_updated": request.query_params.get("updated") == "1",
            "kept_live_languages": kept_live,
            "fallback_jitsi_url": fallback_jitsi_url,
            "catalog": catalog,
            # Services that cannot translate this room's languages are not offered.
            "translation_unfit": catalog.translation_hidden((room.floor_language_code, *snapshot.plan.ai_languages)),
            "audio_choice": room_audio_choice(room),
            "youtube_route": youtube_route(room),
            # Sign in with YouTube (#1087): only once the operator configures a Google client, and only
            # for those its routes admit (event owners and Admins).
            "youtube_connect_enabled": settings.youtube_connect_enabled and admin_flags["is_event_owner"],
            "speech_models": ROOM_SPEECH_MODELS,
            "voice_presets": ROOM_VOICE_PRESETS,
            "ai_language_names": [room_language_name(code) for code in snapshot.plan.ai_languages],
            "voice_language_names": [
                room_language_name(code) for code, delivery in snapshot.plan.languages if delivery == AI_VOICE
            ],
            "vocabulary_entries": vocabulary_entries,
            "vocabulary_imported": request.query_params.get("vocab_imported"),
            "vocabulary_warnings": request.query_params.get("vocab_warnings"),
            "vocabulary_languages": request.query_params.get("vocab_languages"),
            "memberships": memberships,
            **admin_flags,
        },
    )


@router.get("/admin/events/{event_id}/rooms/{room_id}/sender/", dependencies=[Depends(require_event_owner)])
async def admin_room_sender(request: Request, event_id: int, room_id: int):
    """Standalone program audio sender, meant to stay open on the sound-desk machine."""
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await get_room_by_id(session, room_id)
        if room is None or room.event_id != event_id:
            raise HTTPException(status_code=404, detail="Room not found.")
        db_booths = await list_booths_for_room(session, room_id)
        channels = overlay_channels([room], db_booths)
    return templates.TemplateResponse(
        request=request,
        name="admin/program_sender.html",
        context={
            "event": event,
            "room": room,
            "overlay_links": [(channel, _overlay_url(event, room.id, channel.code)) for channel in channels],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/admin/events/{event_id}/rooms/{room_id}/transcripts/", dependencies=[Depends(require_owner_or_coordinator)]
)
async def admin_room_transcripts(request: Request, event_id: int, room_id: int):
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await get_room_by_id(session, room_id)
        if room is None or room.event_id != event_id:
            raise HTTPException(status_code=404, detail="Room not found.")
        booths = await list_booths_for_room(session, room_id)
        # A removed booth's transcript is kept (#1364); list its language so it can still be read.
        stored_codes = await session.scalars(
            select(TranscriptSegment.language_code).where(TranscriptSegment.room_id == room_id).distinct()
        )
        booth_codes = {b.language_code for b in booths}
        removed_booth_languages = sorted(
            ((code, room_language_name(code)) for code in stored_codes if code not in booth_codes and code != "floor"),
            key=lambda item: item[1],
        )
    admin_flags = await get_access_flags(request, event_id=event_id, room_id=room_id)
    return templates.TemplateResponse(
        request=request,
        name="admin/room_transcripts.html",
        context={
            "event": event,
            "room": room,
            "booths": booths,
            "removed_booth_languages": removed_booth_languages,
            **admin_flags,
        },
    )


class TranslationLanguageError(HTTPException):
    """A translation-language validation error that can be shown on its settings form."""


BOOTH_IN_USE_MESSAGE = (
    "Someone is in this booth, it is on air or its captions are running. "
    "Change its language code once everyone has left, it is off air and captions are stopped."
)


def _booth_in_use(booth_id: str) -> bool:
    """Whether anyone is in the booth (or reconnecting to it), it is on air, or its captions are running."""
    state = booths.get_booth_sync(booth_id)
    return booth_id in active_workers or (state is not None and (bool(state.participants) or state.broadcast_unlocked))


async def _translation_form_response(
    request: Request, error: TranslationLanguageError, event_id: int, room_id: int, booth_id: int | None = None
):
    """Re-render browser settings after rollback, retaining JSON errors for other clients."""
    if "text/html" not in request.headers.get("accept", ""):
        raise error
    request.state.translation_error = error.detail
    if booth_id is None:
        response = await admin_room_detail(request, event_id, room_id)
    else:
        response = await admin_booth_detail(request, event_id, room_id, booth_id)
    response.status_code = error.status_code
    return response


def _duplicate_booth_language(language_code: str) -> TranslationLanguageError:
    return TranslationLanguageError(status_code=409, detail=f"Another booth in this room already uses {language_code}.")


def _require_translatable(provider: str | None, model: str | None, language_codes: Iterable[str | None]) -> None:
    """Refuse a translation model that cannot handle the language spoken or a language translated into."""
    if model in RETIRED_TRANSLATION_MODELS:
        raise TranslationLanguageError(
            status_code=400, detail=f"{model} has been retired and no longer translates. Choose another model."
        )
    error = language_support_error(provider, model, language_codes)
    if error:
        raise TranslationLanguageError(status_code=400, detail=error)


def _saved_value(obj: object, attr: str) -> object | None:
    """An attribute's value as last loaded from the database, before this save; None for a new row."""
    state = sa_inspect(obj)
    if state.transient or state.pending:
        return None
    history = getattr(state.attrs, attr).history
    if history.deleted:
        return history.deleted[0]
    return history.unchanged[0] if history.unchanged else getattr(obj, attr)


def _require_speakable(room: Room, provider: str, label: str) -> None:
    """Refuse a voice service that cannot speak a language the room reads aloud, keeping the current one.

    Only what this save changes is checked: a new voice service, or a language that starts being
    read aloud (added, enabled again, or AI voice switched on). A room saved before this rule can
    still save its other settings.
    """
    if not room.floor_tts_enabled:
        return
    changed = provider != _saved_value(room, "floor_tts_provider") or not _saved_value(room, "floor_tts_enabled")
    supported = voice_languages_for(provider)

    def newly_spoken(lang: RoomTranslationLanguage) -> bool:
        return not (_saved_value(lang, "enabled") and _saved_value(lang, "tts_enabled"))

    unsupported = [
        room_language_name(lang.language_code)
        for lang in room.translation_languages
        if lang.enabled and lang.tts_enabled and lang.language_code not in supported and (changed or newly_spoken(lang))
    ]
    if unsupported:
        raise TranslationLanguageError(
            status_code=400,
            detail=f"{label} can't speak {', '.join(unsupported)}. Choose a voice service that can, "
            "or set that language to AI captions in the room setup.",
        )


def _enabled_codes(translation_languages) -> list[str]:
    """The ISO codes of enabled target languages for a room."""
    return [lang.language_code for lang in translation_languages if lang.enabled]


def _apply_ai_settings(room: Room, form: FormData, catalog: EngineCatalog) -> None:
    """Save the room page's AI settings: services, models, voice and translator instructions.

    What a room offers (captions on or off, which languages use AI) belongs to the room setup
    form, so this never switches anything on or off. A service the event can't use, or one
    left out of the form, keeps the room's current choice.
    """
    speech = catalog.find("speech", str(form.get("floor_transcription_provider", "")))
    if speech:
        model = str(form.get("floor_transcription_model", ""))
        allowed = {value for value, _ in ROOM_SPEECH_MODELS.get(speech.provider, ())}
        room.floor_transcription_provider = speech.provider
        room.floor_transcription_model = model if model in allowed else speech.model

    translation = catalog.find("translation", str(form.get("floor_translation_provider", "")))
    if translation:
        model = str(form.get("floor_translation_model", "")).strip()[:100]
        if translation.provider == TranslationProviderEnum.SELF_HOSTED.value:
            model = settings.self_hosted_llm_model_or_default(model) or ""
        elif translation.provider == TranslationProviderEnum.LIBRETRANSLATE.value:
            # LibreTranslate has no model allow-list; the registry id is its only valid model.
            model = LIBRETRANSLATE_MODEL_ID if settings.libretranslate_enabled else ""
        elif translation.provider == TranslationProviderEnum.LOCAL.value:
            model = settings.local_translation_model_or_default(model) or ""
        model = model or translation.model
        # Only a changed choice is checked, so a room saved before this rule can still save its other settings.
        changed = (translation.provider, model) != (room.floor_translation_provider, room.floor_translation_model)
        if changed and room.floor_translation_enabled:
            _require_translatable(
                translation.provider, model, (room.floor_language_code, *_enabled_codes(room.translation_languages))
            )
        room.floor_translation_provider = translation.provider
        room.floor_translation_model = model
    has_translator_settings = "floor_ai_interpreter_persona" in form
    if has_translator_settings:
        room.floor_ai_interpreter_persona = str(form.get("floor_ai_interpreter_persona", "")).strip() or None
        room.floor_ai_interpretation_style = str(form.get("floor_ai_interpretation_style", "")).strip() or None
    # A room with captions but no AI language has no translator settings; its glossary switch sends a marker
    # instead, because an unticked checkbox is simply missing from the form. A form with neither keeps the value.
    if has_translator_settings or "floor_ai_vocabulary_toggle" in form:
        room.floor_ai_vocabulary_enabled = form.get("floor_ai_vocabulary_enabled") == "on"

    voice = catalog.find("voice", str(form.get("floor_tts_provider", "")))
    if voice:
        _require_speakable(room, voice.provider, voice.label)
        room.floor_tts_provider = voice.provider
        preset = str(form.get("floor_tts_voice", "")).strip().upper()
        if preset in {value for value, _ in ROOM_VOICE_PRESETS}:
            room.floor_tts_voice = preset


def _process_room_general_section(room: Room, form: FormData) -> None:
    display_name = form.get("display_name", "").strip()
    jitsi_url = form.get("jitsi_url", "").strip()
    audio_delay_ms = parse_audio_delay_ms(form.get("audio_delay_ms", "0"))
    if display_name:
        room.display_name = display_name
    room.jitsi_url = jitsi_url if jitsi_url else None
    room.audio_delay_ms = audio_delay_ms


async def _process_room_relay_section(session: AsyncSession, room: Room, event_id: int, form: FormData) -> None:
    relay_booth_id_str = form.get("relay_booth_id", "").strip()
    relay_booth_id = int(relay_booth_id_str) if relay_booth_id_str and relay_booth_id_str.lower() != "none" else None
    if relay_booth_id is not None:
        relay_booth = await get_booth_by_id(session, relay_booth_id)
        if relay_booth is None or relay_booth.event_id != event_id:
            raise HTTPException(status_code=404, detail="Booth not found.")
        relay_room = await get_room_by_id(session, relay_booth.room_id)
        if relay_room is None or relay_room.event_id != event_id:
            raise HTTPException(status_code=404, detail="Booth not found.")
    room.relay_booth_id = relay_booth_id


def _process_room_transcription_section(room: Room, form: FormData) -> None:
    room.floor_transcription_enabled = form.get("floor_transcription_enabled") == "on"
    room.floor_transcription_provider = form.get("floor_transcription_provider", "local").strip().lower() or "none"
    room.floor_transcription_model = form.get("floor_transcription_model", "tiny").strip()
    room.floor_language_code = form.get("floor_language_code", "").strip() or None


def _room_translation_choice(form: FormData, form_section: str) -> tuple[bool, str | None, str | None]:
    """The translation switch, provider and model the form asks for."""
    floor_translation_enabled = form.get("floor_translation_enabled") == "on"
    floor_translation_provider = form.get("floor_translation_provider", "").strip() or None
    floor_translation_model = form.get("floor_translation_model", "").strip() or None
    if floor_translation_provider == TranslationProviderEnum.SELF_HOSTED.value:
        # Turning translation off must still work after the server setting is removed.
        if floor_translation_enabled and form_section in ("", "translation") and not settings.self_hosted_llm_enabled:
            raise HTTPException(status_code=400, detail="Self-hosted translation is not configured on this server")
        floor_translation_model = settings.self_hosted_llm_model_or_default(floor_translation_model)
    elif floor_translation_provider == TranslationProviderEnum.LIBRETRANSLATE.value:
        # Turning translation off must still work after the server setting is removed.
        if floor_translation_enabled and form_section in ("", "translation") and not settings.libretranslate_enabled:
            raise HTTPException(status_code=400, detail="LibreTranslate is not configured on this server")
        floor_translation_model = LIBRETRANSLATE_MODEL_ID if settings.libretranslate_enabled else None
    elif floor_translation_provider == TranslationProviderEnum.LOCAL.value:
        if (
            floor_translation_enabled
            and form_section in ("", "translation")
            and not settings.local_translation_model_list
        ):
            raise HTTPException(status_code=400, detail="Built-in translation is not offered on this server")
        floor_translation_model = settings.local_translation_model_or_default(floor_translation_model)
    return floor_translation_enabled, floor_translation_provider, floor_translation_model


def _require_room_form_translatable(room: Room, form: FormData, form_section: str) -> None:
    """Refuse the form when the translation it would leave the room with cannot handle its languages.

    Called before any section is applied, and it only checks when the form changes the
    translation setup, so a room saved before this rule can still save its other settings
    and can always turn translation off.
    """
    saves_translation = form_section in ("", "translation")
    saves_source = form_section in ("", "transcription")
    before = (
        room.floor_translation_enabled,
        room.floor_translation_provider,
        room.floor_translation_model,
        room.floor_language_code,
        sorted(_enabled_codes(room.translation_languages)),
    )
    after = before
    if saves_translation:
        enabled, provider, model = _room_translation_choice(form, form_section)
        after = (enabled, provider, model, before[3], sorted(set(form.getlist("floor_translation_languages"))))
    if saves_source:
        after = (*after[:3], form.get("floor_language_code", "").strip() or None, after[4])
    if after != before and after[0]:
        _require_translatable(after[1], after[2], (after[3], *after[4]))


def _process_room_translation_section(session: AsyncSession, room: Room, form: FormData, form_section: str) -> None:
    floor_translation_enabled, floor_translation_provider, floor_translation_model = _room_translation_choice(
        form, form_section
    )

    room.floor_translation_enabled = floor_translation_enabled
    room.floor_translation_provider = floor_translation_provider
    room.floor_translation_model = floor_translation_model
    room.floor_ai_interpreter_persona = form.get("floor_ai_interpreter_persona", "").strip() or None
    room.floor_ai_interpretation_style = form.get("floor_ai_interpretation_style", "").strip() or None
    room.floor_ai_vocabulary_enabled = form.get("floor_ai_vocabulary_enabled") == "on"

    floor_translation_languages = form.getlist("floor_translation_languages")
    existing_langs = {lang.language_code: lang for lang in room.translation_languages}
    requested_codes = set(floor_translation_languages)
    for code, lang in existing_langs.items():
        if code not in requested_codes:
            lang.enabled = False
    for code in requested_codes:
        if code in existing_langs:
            existing_langs[code].enabled = True
        else:
            lang_obj = pycountry.languages.get(alpha_2=code)
            lang_name = lang_obj.name if lang_obj else code
            new_lang = RoomTranslationLanguage(
                room_id=room.id, language_code=code, language_name=lang_name, enabled=True, tts_enabled=True
            )
            session.add(new_lang)
            # Also on the relationship, so checks later in the same save (the voice service) see it.
            room.translation_languages.append(new_lang)


def _process_room_tts_section(room: Room, form: FormData) -> None:
    room.floor_tts_enabled = form.get("floor_tts_enabled") == "on"
    floor_tts_provider = (form.get("floor_tts_provider", "deepgram") or "deepgram").strip().lower() or "deepgram"
    if floor_tts_provider not in {"deepgram", "supertonic", "elevenlabs"}:
        floor_tts_provider = "deepgram"
    _require_speakable(room, floor_tts_provider, brand_name(floor_tts_provider))
    room.floor_tts_provider = floor_tts_provider

    floor_tts_voice = (form.get("floor_tts_voice", "M1") or "M1").strip().upper() or "M1"
    if floor_tts_voice not in {"M1", "M2", "M3", "M4", "M5", "F1", "F2", "F3", "F4", "F5"}:
        floor_tts_voice = "M1"
    room.floor_tts_voice = floor_tts_voice


async def _process_room_ai_section(session: AsyncSession, room: Room, event_id: int, form: FormData) -> None:
    event = await get_event_by_id(session, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found.")
    _apply_ai_settings(room, form, engine_catalog(event))


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/edit",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_edit_room(request: Request, event_id: int, room_id: int):
    """Update settings and configuration for an event room."""
    form = await request.form()
    form_section = form.get("form_section", "").strip()

    try:
        async with room_lock(room_id), get_session() as session:
            room = await get_room_by_id(session, room_id)
            if room is None or room.event_id != event_id:
                raise HTTPException(status_code=404, detail="Room not found.")

            _require_room_form_translatable(room, form, form_section)

            if not form_section or form_section == "general":
                _process_room_general_section(room, form)

            if form_section == "monitor":
                room.monitor_floor_enabled = form.get("monitor_floor_enabled") == "on"
                room.monitor_meeting_enabled = form.get("monitor_meeting_enabled") == "on"

            if not form_section or form_section == "relay":
                await _process_room_relay_section(session, room, event_id, form)

            if not form_section or form_section == "transcription":
                _process_room_transcription_section(room, form)

            if not form_section or form_section == "translation":
                _process_room_translation_section(session, room, form, form_section)

            if not form_section or form_section == "tts":
                _process_room_tts_section(room, form)

            if form_section == "ai":
                await _process_room_ai_section(session, room, event_id, form)

            await session.flush()
    except TranslationLanguageError as error:
        return await _translation_form_response(request, error, event_id, room_id)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/{room_id}/"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _vocabulary_result_url(event_id: int, room_id: int, imported: int, warnings: list[str], languages: set[str]) -> str:
    query = urllib.parse.urlencode(
        {
            "vocab_imported": imported,
            "vocab_warnings": " | ".join(warnings[:5]),
            "vocab_languages": ", ".join(sorted(languages)),
        }
    )
    return f"/admin/events/{event_id}/rooms/{room_id}/?{query}"


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/ai-vocabulary/upload",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_upload_ai_vocabulary(request: Request, event_id: int, room_id: int):
    form = await request.form()
    upload = form.get("vocabulary_file")
    if upload is None or not getattr(upload, "filename", ""):
        raise HTTPException(status_code=400, detail="Select a vocabulary CSV file.")
    if not upload.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Vocabulary uploads must be CSV files.")
    content = await upload.read()
    if len(content) > 2_000_000:
        raise HTTPException(status_code=413, detail="Vocabulary CSV files must be 2 MB or smaller.")
    try:
        csv_text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="Vocabulary CSV must use UTF-8 encoding.") from exc

    parsed_entries, warnings = parse_vocabulary_csv(csv_text)
    replace_existing = form.get("import_mode") == "replace"
    imported = 0
    languages: set[str] = set()
    async with get_session() as session:
        try:
            await validate_vocabulary_scope(session, event_id, room_id=room_id)
        except VocabularyScopeError as exc:
            raise HTTPException(status_code=404, detail="Room not found.") from exc
        existing_entries = list(
            await session.scalars(
                select(AIVocabularyEntry).where(
                    AIVocabularyEntry.event_id == event_id,
                    AIVocabularyEntry.room_id == room_id,
                )
            )
        )
        if replace_existing and parsed_entries:
            await session.execute(
                delete(AIVocabularyEntry).where(
                    AIVocabularyEntry.event_id == event_id,
                    AIVocabularyEntry.room_id == room_id,
                )
            )
            accepted = VocabularyOverlapIndex()
        else:
            accepted = VocabularyOverlapIndex()
            for existing in existing_entries:
                accepted.add(existing)

        for entry in parsed_entries:
            if accepted.conflicts(entry):
                warnings.append(
                    f"Existing duplicate: '{entry.source_term}' for target language '{entry.target_language}'"
                )
                continue
            accepted.add(entry)
            languages.add(entry.target_language)
            session.add(
                AIVocabularyEntry(
                    event_id=event_id,
                    room_id=room_id,
                    source_term=entry.source_term,
                    target_language=entry.target_language,
                    target_term=entry.target_term,
                    description=entry.description,
                    case_sensitive=entry.case_sensitive,
                    match_type=entry.match_type,
                    priority=entry.priority,
                )
            )
            imported += 1
        await session.flush()

    return safe_redirect(
        url=_vocabulary_result_url(event_id, room_id, imported, warnings, languages),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get(
    "/admin/events/{event_id}/rooms/{room_id}/ai-vocabulary/export",
    dependencies=[Depends(require_owner_or_coordinator)],
)
async def admin_export_ai_vocabulary(event_id: int, room_id: int):
    async with get_session() as session:
        try:
            await validate_vocabulary_scope(session, event_id, room_id=room_id)
        except VocabularyScopeError as exc:
            raise HTTPException(status_code=404, detail="Room not found.") from exc
        entries = list(
            await session.scalars(
                select(AIVocabularyEntry)
                .where(AIVocabularyEntry.event_id == event_id, AIVocabularyEntry.room_id == room_id)
                .order_by(AIVocabularyEntry.priority.desc(), AIVocabularyEntry.source_term)
            )
        )
    return Response(
        serialize_vocabulary_csv(entries),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="room-{room_id}-ai-vocabulary.csv"'},
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/ai-vocabulary/delete",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_delete_ai_vocabulary(request: Request, event_id: int, room_id: int):
    form = await request.form()
    entry_id = form.get("entry_id", "").strip()
    async with get_session() as session:
        try:
            await validate_vocabulary_scope(session, event_id, room_id=room_id)
        except VocabularyScopeError as exc:
            raise HTTPException(status_code=404, detail="Room not found.") from exc
        statement = delete(AIVocabularyEntry).where(
            AIVocabularyEntry.event_id == event_id,
            AIVocabularyEntry.room_id == room_id,
        )
        if entry_id != "all":
            try:
                statement = statement.where(AIVocabularyEntry.id == int(entry_id))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid vocabulary entry ID.") from exc
        await session.execute(statement)
    return safe_redirect(url=f"/admin/events/{event_id}/rooms/{room_id}/", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/api/admin/providers/translation/models", dependencies=[Depends(require_owner_or_coordinator)])
async def get_translation_models():
    models = {**TRANSLATION_MODELS}
    # Built-in and self-hosted models are offered only as far as the server's allow lists go.
    models.pop(TranslationProviderEnum.LOCAL.value, None)
    if settings.local_translation_model_list:
        models[TranslationProviderEnum.LOCAL.value] = list(settings.local_translation_model_list)
    if settings.self_hosted_llm_enabled:
        models[TranslationProviderEnum.SELF_HOSTED.value] = list(settings.self_hosted_llm_model_list)
    if settings.libretranslate_enabled:
        models[TranslationProviderEnum.LIBRETRANSLATE.value] = [LIBRETRANSLATE_MODEL_ID]
    return models


MAX_AUDIO_DELAY_MS = 10_000


def parse_audio_delay_ms(value: object) -> int:
    try:
        delay_ms = int(str(value or "0").strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="Audio synchronization delay must be an integer.")
    if delay_ms < 0 or delay_ms > MAX_AUDIO_DELAY_MS:
        raise HTTPException(status_code=400, detail="Audio synchronization delay must be between 0 and 10000 ms.")
    return delay_ms


class APIKeyCreateRequest(BaseModel):
    name: str


@router.get("/admin/api/events/{event_id}/api-keys", dependencies=[Depends(require_event_owner)])
async def admin_list_api_keys(request: Request, event_id: int):
    async with get_session() as session:
        keys = await get_api_keys_for_event(session, event_id)
        return [
            {
                "id": k.id,
                "name": k.name,
                "preview": k.preview,
                "created_at": k.created_at.isoformat(),
                "active": k.active,
            }
            for k in keys
        ]


@router.post(
    "/admin/api/events/{event_id}/api-keys", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_create_api_key(request: Request, event_id: int, data: APIKeyCreateRequest):
    if not data.name or not data.name.strip():
        raise HTTPException(status_code=400, detail="API Key name cannot be blank.")

    async with get_session() as session:
        from sqlalchemy import select

        from portal.models import EventAPIKey

        # Check if active key with same name exists for this event
        stmt = select(EventAPIKey).where(
            EventAPIKey.event_id == event_id, EventAPIKey.name == data.name.strip(), EventAPIKey.active
        )
        existing = await session.execute(stmt)
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=400, detail=f"An active API Key named '{data.name.strip()}' already exists."
            )

        api_key, raw_key = await create_api_key(session, event_id, data.name.strip())
        return {
            "id": api_key.id,
            "name": api_key.name,
            "preview": api_key.preview,
            "created_at": api_key.created_at.isoformat(),
            "raw_key": raw_key,
        }


@router.delete(
    "/admin/api/events/{event_id}/api-keys/{key_id}",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_delete_api_key(request: Request, event_id: int, key_id: int):
    async with get_session() as session:
        success = await revoke_api_key(session, key_id, event_id)
        if not success:
            raise HTTPException(status_code=404, detail="API Key not found or already revoked")
        return {"success": True}


# Legacy room-scoped API retained for coordinators and scripts. It drives the
# same managed meeting agent as the room page, so the reconcile loop owns retries
# and starts the floor worker once audio arrives.
@router.post(
    "/api/rooms/{room_id}/floor-transcription/start",
    dependencies=[Depends(require_room_event_access), Depends(require_admin_csrf)],
)
async def api_start_floor_transcription(room_id: int):
    async with room_lock(room_id), get_session() as session:
        room = await get_room_by_id(session, room_id)
        if not room or not room.floor_transcription_enabled:
            raise HTTPException(status_code=400, detail="Floor transcription not enabled or invalid room")
        if room.floor_source == "program_ingest":
            raise HTTPException(
                status_code=409,
                detail="Program ingest owns the floor; transcription starts automatically when audio arrives",
            )
        if room.floor_transcription_provider == "none":
            raise HTTPException(status_code=400, detail="Cannot start transcription with 'none' provider")
        event = await get_event_by_id(session, room.event_id)
        if not event:
            raise HTTPException(status_code=400, detail="Event not found")
        await meeting_source.connect(room, event, None, confirm_source_change=False)
    return {"status": "started"}


@router.post(
    "/api/rooms/{room_id}/floor-transcription/stop",
    dependencies=[Depends(require_room_event_access), Depends(require_admin_csrf)],
)
async def api_stop_floor_transcription(room_id: int):
    async with room_lock(room_id), get_session() as session:
        room = await get_room_by_id(session, room_id)
        if not room:
            raise HTTPException(status_code=400, detail="Invalid room")
        if room.floor_source == "program_ingest":
            raise HTTPException(
                status_code=409, detail="Revoke or disable program ingest in the room settings to stop its floor source"
            )
        event = await get_event_by_id(session, room.event_id)
        if not event:
            raise HTTPException(status_code=400, detail="Event not found")
        stopped = await meeting_source.disconnect(room, event)
    if not stopped:
        # Mirror the owner route: the agent may still be in the meeting until reconcile retries.
        return JSONResponse({"status": "stopping", "cleanup_pending": True}, status_code=202)
    return {"status": "stopped"}


@router.get("/api/rooms/{room_id}/floor-transcription/status", dependencies=[Depends(require_room_event_access)])
async def api_floor_transcription_status(room_id: int):
    async with get_session() as session:
        room = await get_room_by_id(session, room_id)
        if not room:
            raise HTTPException(status_code=404, detail="Invalid room")
        event = await get_event_by_id(session, room.event_id)
        if not event:
            raise HTTPException(status_code=404, detail="Event not found")
        body = meeting_source.status(room)
    # Keep the pre-managed fields with their original meaning (raw bot stage such as
    # launching, in_meeting or dead) so existing scripts and monitors keep working;
    # the managed lifecycle is reported separately in "state".
    body["bot_reachable"], body["stage"], body["running"] = await meeting_source.bot_stage(event.slug, room.id)
    return body


@router.get("/api/rooms/{room_id}/translation-health", dependencies=[Depends(require_room_event_access)])
async def api_room_translation_health(room_id: int):
    health = translation_metrics.room(room_id, settings.translation_max_lag_seconds or None)
    return {
        "state": health.state,
        "translated": health.translated,
        "failed": health.failed,
        "stale": health.stale,
        "window_seconds": int(translation_metrics.window),
        "complete": translation_metrics.complete,
    }


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/delete",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_delete_room(request: Request, event_id: int, room_id: int):
    async with get_session() as session:
        room = await get_room_by_id(session, room_id)
        if room is None or room.event_id != event_id:
            raise HTTPException(status_code=404, detail="Room not found.")
        deleted_booths = await _booth_keys(session, room_id=room_id)
        await revoke_booths_for_deleted_entity(session, level="room", target_id=room_id)
        await delete_room(session, room_id)
    await end_deleted_booths(deleted_booths)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/"), status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/admin/events/{event_id}/rooms/{room_id}/booths/", dependencies=[Depends(require_owner_or_coordinator)])
async def admin_booth_list(request: Request, event_id: int, room_id: int):
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await get_room_by_id(session, room_id)
        if room is None or room.event_id != event_id:
            raise HTTPException(status_code=404, detail="Room not found.")
        db_booths = await list_booths_for_room(session, room_id)
    booth_statuses = []
    for b in db_booths:
        bid = make_booth_id(event.slug, b.room_id, b.language_code)
        mem_booth = booths.get_booth_sync(bid)
        is_live = mem_booth is not None and mem_booth.ingest_status == "connected"
        booth_statuses.append({"db": b, "booth_id": bid, "is_live": is_live})
    admin_flags = await get_access_flags(request, event_id=event_id, room_id=room_id)
    return templates.TemplateResponse(
        request=request,
        name="admin/booth_list.html",
        context={"event": event, "room": room, "booths": booth_statuses, **admin_flags},
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_create_booth(request: Request, event_id: int, room_id: int):
    form = await request.form()
    language_code = form.get("language_code", "").strip().lower()
    language_name = form.get("language_name", "").strip()
    if not language_code or not language_name:
        return safe_redirect(
            url=management_url(request, f"events/{event_id}/rooms/{room_id}/booths/"),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    redirect_path = f"events/{event_id}/rooms/{room_id}/booths/"
    async with get_session() as session:
        await room_in_event(session, event_id, room_id)
    try:
        created = await _create_booth_unless_duplicate(
            event_id=event_id,
            room_id=room_id,
            language_code=language_code,
            language_name=language_name,
        )
        if not created:
            redirect_path += "?error=duplicate_language"
    except ValueError:
        redirect_path += "?error=invalid_language_code"
    except Exception as e:
        logger.warning(f"Error creating booth: {e}")
    return safe_redirect(
        url=management_url(request, redirect_path),
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _overlay_url(event: Event, room_id: int, language_code: str) -> str | None:
    """Absolute OBS / vMix subtitle overlay URL for a caption channel; None until the event has a join code."""
    if not event.listener_join_code:
        return None
    query = urllib.parse.urlencode({"code": event.listener_join_code})
    return f"{settings.public_base_url.rstrip('/')}/overlay/{event.slug}/{room_id}/{language_code}?{query}"


# What the booth page says after a save. Only these keys are read from the redirect's query string.
BOOTH_SAVE_NOTICES = {
    "captions": "Caption settings saved.",
    "translations": "Translation settings saved.",
    "settings": "Booth details saved.",
}
BOOTH_WORKER_NOTICES = {
    "restarted": "The caption worker was restarted with the saved settings.",
    "stopped": "The caption worker was stopped.",
    "kept": "Nothing changed, so the caption worker kept running.",
    "off": "Captions stay off.",
    "failed": "The caption worker could not be started, so there are no live captions right now. Try saving again in a moment.",
}
BOOTH_ERROR_NOTICES = {
    "invalid_email": INVALID_EMAIL,
    "model": "That caption model is no longer supported. Pick another model and save again; nothing was changed.",
    "server": "That service is not available on this server. Pick another service and save again; nothing was changed.",
    "api_off": "External transcription is turned off for this event. Turn it on under API keys, or pick Local; nothing was changed.",
    "no_key": "That service has no API key on this event. Add its key under API keys, or pick another service; nothing was changed.",
    "api_off_no_key": "External transcription is turned off for this event and that service has no API key. Turn it on and add the key under API keys, or pick Local; nothing was changed.",
}
BOOTH_IDLE_WORKER_NOTICE = "These settings are used the next time an interpreter goes live."


def _kept_speech_hint(event: Event, catalog: EngineCatalog, provider: str) -> str:
    """What to do to keep using a saved caption service that is no longer offered."""
    if catalog.unavailable_reasons.get(provider):
        return "not available on this server"
    try:
        has_key = bool(get_api_key(event, ProviderEnum(provider)))
    except ValueError:  # a provider name this version no longer knows
        has_key = False
    if has_key and not event.transcription_api_enabled:
        return "turn on external transcription to keep using it"
    return "add its API key to keep using it"


def _booth_saved_notice(request: Request) -> str | None:
    saved = BOOTH_SAVE_NOTICES.get(request.query_params.get("saved", ""))
    if saved is None:
        return None
    if request.query_params.get("saved") != "captions":
        return saved
    worker = BOOTH_WORKER_NOTICES.get(request.query_params.get("worker", ""), BOOTH_IDLE_WORKER_NOTICE)
    return f"{saved} {worker}"


def _booth_error_notice(request: Request) -> str | None:
    return BOOTH_ERROR_NOTICES.get(request.query_params.get("error", ""))


def _booth_saved_url(
    request: Request, event_id: int, room_id: int, booth_id: int, saved: str, worker: str = "", error: str = ""
) -> str:
    """Back to the booth page on the tab that was saved, with a note on what happened."""
    if error:
        query = urllib.parse.urlencode({"error": error})
        return management_url(request, f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/?{query}#{saved}")
    query = urllib.parse.urlencode({"saved": saved, **({"worker": worker} if worker else {})})
    return management_url(request, f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/?{query}#{saved}")


@router.get(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/", dependencies=[Depends(require_owner_or_coordinator)]
)
async def admin_booth_detail(request: Request, event_id: int, room_id: int, booth_id: int):
    """Render booth settings and any translation validation error."""
    admin_flags = await get_access_flags(request, event_id=event_id, room_id=room_id)
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        room = await room_in_event(session, event_id, room_id)
        db_booth = await get_booth_by_id(session, booth_id)
        if db_booth is None or db_booth.event_id != event_id or db_booth.room_id != room_id:
            raise HTTPException(status_code=404, detail="Booth not found.")
        tokens = await list_tokens_for_booth(session, booth_id)
        users = await list_users(session)
        memberships = await list_memberships_for_booth(session, booth_id)
    membership_map = {m.user_id: m for m in memberships}
    bid = make_booth_id(event.slug, db_booth.room_id, db_booth.language_code)
    mediamtx_path = make_mediamtx_path(event.slug, db_booth.room_id, db_booth.language_code)
    whep_url = f"{settings.mediamtx_whip_base}/{mediamtx_path}/whep"
    mem_booth = booths.get_booth_sync(bid)
    is_live = mem_booth is not None and mem_booth.ingest_status == "connected"
    participants = list(mem_booth.participants.values()) if mem_booth else []
    active_interpreter = None
    if mem_booth and mem_booth.active_interpreter_id:
        active_interpreter = mem_booth.participants.get(mem_booth.active_interpreter_id)
    translation_languages_dataset = [
        {"code": lang.alpha_2, "name": lang.name} for lang in pycountry.languages if hasattr(lang, "alpha_2")
    ]
    translation_languages_dataset.sort(key=lambda x: x["name"])
    enabled_translation_language_codes = [lang.language_code for lang in db_booth.translation_languages if lang.enabled]
    # Coordinators only see the Overview tab, so only event owners need the engine catalog and model lists.
    catalog = None
    speech_models: dict = {}
    translation_models: dict = {}
    saved_speech_model = db_booth.transcription_model
    kept_speech_hint = ""
    if admin_flags["is_event_owner"]:
        # The saved model stays selectable even when it is no longer offered, so saving never swaps it silently.
        speech_models = {provider: list(models) for provider, models in booth_speech_models().items()}
        translation_models = {
            provider: [(model, model) for model in models] for provider, models in TRANSLATION_MODELS.items()
        }
        # Booths saved before the streaming ElevenLabs model was named scribe_v2_realtime still say scribe_v2.
        saved_speech_model = db_booth.transcription_model
        if saved_speech_model == "scribe_v2":
            saved_speech_model = "scribe_v2_realtime"
        for models, saved_provider, saved_model, retired in (
            (
                speech_models,
                db_booth.transcription_provider,
                saved_speech_model,
                frozenset(RETIRED_OPENAI_REALTIME_MODELS),
            ),
            (translation_models, db_booth.translation_provider, db_booth.translation_model, RETIRED_TRANSLATION_MODELS),
        ):
            if not saved_provider:  # a new booth has no translation service saved yet
                continue
            offered = models.setdefault(saved_provider, [])
            if saved_model and saved_model not in {value for value, _ in offered}:
                offered.append((saved_model, f"{saved_model} ({'retired' if saved_model in retired else 'current'})"))
        if settings.self_hosted_llm_enabled:
            # Set after the step above: a self-hosted model the server no longer lists can't be saved, so it isn't offered.
            translation_models[TranslationProviderEnum.SELF_HOSTED.value] = [
                (model, model) for model in settings.self_hosted_llm_model_list
            ]
        if settings.libretranslate_enabled:
            # LibreTranslate has one engine; the booth form offers its single registry id.
            translation_models[TranslationProviderEnum.LIBRETRANSLATE.value] = [
                (LIBRETRANSLATE_MODEL_ID, "LibreTranslate")
            ]
        # Likewise a built-in model the server no longer offers can't be saved.
        translation_models[TranslationProviderEnum.LOCAL.value] = [
            (model, model) for model in settings.local_translation_model_list
        ]
        catalog = engine_catalog(event)
        kept_speech_hint = _kept_speech_hint(event, catalog, db_booth.transcription_provider)
    return templates.TemplateResponse(
        request=request,
        name="admin/booth_detail.html",
        context={
            "event": event,
            "room": room,
            "booth": db_booth,
            "catalog": catalog,
            "translation_unfit": (
                catalog.translation_hidden((db_booth.language_code, *enabled_translation_language_codes))
                if catalog
                else set()
            ),
            "kept_speech_hint": kept_speech_hint,
            "speech_models": speech_models,
            "saved_speech_model": saved_speech_model,
            "translation_models": translation_models,
            "saved_notice": _booth_saved_notice(request),
            "error_notice": getattr(request.state, "translation_error", None) or _booth_error_notice(request),
            "show_next_steps": not (db_booth.transcription_enabled or db_booth.translation_enabled),
            "retired_translation_model": (
                db_booth.translation_model if db_booth.translation_model in RETIRED_TRANSLATION_MODELS else ""
            ),
            "booth_id": bid,
            "mediamtx_path": mediamtx_path,
            "whep_url": whep_url,
            "overlay_url": _overlay_url(event, db_booth.room_id, db_booth.language_code),
            "is_live": is_live,
            "participants": participants,
            "active_interpreter": active_interpreter,
            "tokens": tokens,
            "users": users,
            "memberships": memberships,
            "membership_map": membership_map,
            "translation_languages_dataset": translation_languages_dataset,
            "enabled_translation_language_codes": enabled_translation_language_codes,
            **admin_flags,
        },
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/members/",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_add_room_member(request: Request, event_id: int, room_id: int):
    """Add or update a room membership assignment for a user."""
    async with get_session() as session:
        await room_in_event(session, event_id, room_id)
    form = await request.form()
    email = form.get("email", "").strip()
    role = form.get("role", "").strip()
    if role and assignment_error(role, "room"):
        return invalid_role_redirect(request, f"events/{event_id}/rooms/{room_id}/", role)
    if email and not (email := clean_email(email)):
        return invalid_email_redirect(request, f"events/{event_id}/rooms/{room_id}/")
    if email:
        async with get_session() as session:
            room = await room_in_event(session, event_id, room_id)
            user = await get_user_by_email(session, email)
            if not user:
                display_name = email.split("@")[0]
                user = await create_user(session, email=email, display_name=display_name, email_verified=False)

            uid = user.id
            if role:
                try:
                    await set_room_membership(session, user_id=uid, room_id=room_id, role=role)
                    await revoke_membership_push(session, user_id=uid, level="room", target_id=room_id)
                    # Send invite
                    event = await get_event_by_id(session, event_id)
                    if event and room:
                        target_url = MY_EVENTS_URL
                        await _send_admin_invite(
                            session, user, role, f"room ({room.display_name}) for {event.display_name}", target_url
                        )
                except ValueError:
                    return safe_redirect(
                        url=management_url(
                            request,
                            f"events/{event_id}/rooms/{room_id}/?error=invalid_role&role={urllib.parse.quote(role)}",
                        ),
                        status_code=status.HTTP_303_SEE_OTHER,
                    )
            else:
                memberships = await list_memberships_for_room(session, room_id)
                for m in memberships:
                    if m.user_id == uid:
                        await remove_room_membership(session, m.id)
                        await revoke_membership_push(session, user_id=uid, level="room", target_id=room_id)
                        break
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/{room_id}/"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/members/{membership_id}/invite",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_invite_room_member(request: Request, event_id: int, room_id: int, membership_id: int):
    """Send an invitation email to a room member."""
    async with get_session() as session:
        room = await room_in_event(session, event_id, room_id)
        membership = await session.scalar(
            select(RoomMembership).where(RoomMembership.id == membership_id, RoomMembership.room_id == room_id)
        )
        if membership is None:
            raise HTTPException(status_code=404, detail="Membership not found.")
        user = await get_user_by_id(session, membership.user_id)
        event = await get_event_by_id(session, event_id)
        if user and event:
            target_url = MY_EVENTS_URL
            await _send_admin_invite(
                session, user, membership.role, f"room ({room.display_name}) for {event.display_name}", target_url
            )
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/{room_id}/?success=invite_sent"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/members/{membership_id}/delete",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_remove_room_member(request: Request, event_id: int, room_id: int, membership_id: int):
    """Remove a room membership assignment."""
    try:
        async with get_session() as session:
            await room_in_event(session, event_id, room_id)
            membership = await session.scalar(
                select(RoomMembership).where(RoomMembership.id == membership_id, RoomMembership.room_id == room_id)
            )
            if membership is None:
                raise HTTPException(status_code=404, detail="Membership not found.")
            await remove_team_assignment(session, event_id=event_id, level="room", membership_id=membership_id)
    except TeamError as exc:
        return await render_team(request, event_id, error=str(exc), status_code=400)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/{room_id}/"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/members/",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_add_booth_member(request: Request, event_id: int, room_id: int, booth_id: int):
    """Add or update a booth membership assignment for a user."""
    async with get_session() as session:
        await booth_in_room(session, event_id, room_id, booth_id)
    form = await request.form()
    email = form.get("email", "").strip()
    role = form.get("role", "").strip()
    if role and assignment_error(role, "booth"):
        return invalid_role_redirect(request, f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/", role)
    if email and not (email := clean_email(email)):
        return invalid_email_redirect(request, f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/")
    if email:
        async with get_session() as session:
            booth = await booth_in_room(session, event_id, room_id, booth_id)
            user = await get_user_by_email(session, email)
            if not user:
                display_name = email.split("@")[0]
                user = await create_user(session, email=email, display_name=display_name, email_verified=False)

            uid = user.id
            if role:
                try:
                    await set_booth_membership(session, user_id=uid, booth_id=booth_id, role=role)
                    await revoke_membership_push(session, user_id=uid, level="booth", target_id=booth_id)
                    # Send invite
                    event = await get_event_by_id(session, event_id)
                    if event and booth:
                        target_url = MY_EVENTS_URL
                        await _send_admin_invite(
                            session, user, role, f"booth ({booth.language_code}) for {event.display_name}", target_url
                        )
                except ValueError:
                    return safe_redirect(
                        url=management_url(
                            request,
                            f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/?error=invalid_role&role={urllib.parse.quote(role)}",
                        ),
                        status_code=status.HTTP_303_SEE_OTHER,
                    )
            else:
                memberships = await list_memberships_for_booth(session, booth_id)
                for m in memberships:
                    if m.user_id == uid:
                        await remove_booth_membership(session, m.id)
                        await revoke_membership_push(session, user_id=uid, level="booth", target_id=booth_id)
                        break
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/members/{membership_id}/invite",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_invite_booth_member(request: Request, event_id: int, room_id: int, booth_id: int, membership_id: int):
    """Send an invitation email to a booth member."""
    async with get_session() as session:
        booth = await booth_in_room(session, event_id, room_id, booth_id)
        membership = await session.scalar(
            select(BoothMembership).where(BoothMembership.id == membership_id, BoothMembership.booth_id == booth_id)
        )
        if membership is None:
            raise HTTPException(status_code=404, detail="Membership not found.")
        user = await get_user_by_id(session, membership.user_id)
        event = await get_event_by_id(session, event_id)
        if user and event and booth:
            target_url = MY_EVENTS_URL
            await _send_admin_invite(
                session, user, membership.role, f"booth ({booth.language_code}) for {event.display_name}", target_url
            )
    return safe_redirect(
        url=management_url(
            request,
            f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/?success=invite_sent",
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/members/{membership_id}/delete",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_remove_booth_member(request: Request, event_id: int, room_id: int, booth_id: int, membership_id: int):
    """Remove a booth membership assignment."""
    try:
        async with get_session() as session:
            await booth_in_room(session, event_id, room_id, booth_id)
            membership = await session.scalar(
                select(BoothMembership).where(BoothMembership.id == membership_id, BoothMembership.booth_id == booth_id)
            )
            if membership is None:
                raise HTTPException(status_code=404, detail="Membership not found.")
            await remove_team_assignment(session, event_id=event_id, level="booth", membership_id=membership_id)
    except TeamError as exc:
        return await render_team(request, event_id, error=str(exc), status_code=400)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/delete",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_delete_booth(request: Request, event_id: int, room_id: int, booth_id: int):
    """Delete an interpretation booth from a room."""
    async with get_session() as session:
        await booth_in_room(session, event_id, room_id, booth_id)
        deleted_booths = await _booth_keys(session, booth_id=booth_id)
        await revoke_booths_for_deleted_entity(session, level="booth", target_id=booth_id)
        await delete_booth(session, booth_id)
    await end_deleted_booths(deleted_booths)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/{room_id}/booths/"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def _lock_booth_for_settings(session, booth_id: int) -> None:
    """Serialize translation settings saves for one booth, as ``_lock_event_for_request`` does for events.

    Each save reads the booth's language rows and then adds or disables rows. Two overlapping saves
    would both work from the rows they read: different selections could both stay enabled, and the
    same new code would be inserted twice and fail on the unique index. PostgreSQL takes a row lock.
    SQLite ignores ``FOR UPDATE``, so a no-op update takes the database write lock instead. Either
    lock is held until the save commits, so the next save reads the rows it left.
    """
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(
            update(DBBooth)
            .where(DBBooth.id == booth_id)
            .values(translation_enabled=DBBooth.translation_enabled)
            .execution_options(synchronize_session=False)
        )
    else:
        await session.execute(select(DBBooth.id).where(DBBooth.id == booth_id).with_for_update())


def _clean_booth_target_languages(codes: list[str], saved: set[str]) -> list[str]:
    """The submitted target languages as the lowercase codes room setup offers, each once.

    Each code gets one row per booth, so a repeat or a second spelling ("ES" next to "es")
    would break the save or translate every segment twice. Empty values are skipped. A code
    the booth already has, in any case, is kept in its saved spelling: the language picker
    sends back saved codes it does not list, and refusing them would block every later save
    of the booth, while a new row for "es" next to a saved "ES" would translate twice.
    """
    # Sorted so that when both "ES" and "es" are saved, the lowercase row is the one kept.
    saved_spelling = {code.strip().lower(): code for code in sorted(saved)}
    cleaned: list[str] = []
    for raw in codes:
        key = raw.strip().lower()
        if not key:
            continue
        if key not in saved_spelling and key not in ROOM_LANGUAGE_NAMES:
            raise TranslationLanguageError(
                status_code=400, detail="One of the chosen translation languages isn't recognised."
            )
        code = saved_spelling.get(key, key)
        if code not in cleaned:
            cleaned.append(code)
    return cleaned


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/translation-settings",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_booth_translation_settings(
    request: Request,
    event_id: int,
    room_id: int,
    booth_id: int,
    translation_enabled: bool | None = Form(False),
    translation_provider: str = Form("openai"),
    translation_model: str = Form("gpt-4o-mini"),
    translation_languages: list[str] = Form([]),
):
    """Save supported translation settings or return the validation error to the form."""
    try:
        async with get_session() as session:
            await _lock_booth_for_settings(session, booth_id)
            db_booth = await booth_in_room(session, event_id, room_id, booth_id)
            translation_languages = _clean_booth_target_languages(
                translation_languages, {lang.language_code for lang in db_booth.translation_languages}
            )
            event = await get_event_by_id(session, event_id)
            if event is None:
                raise HTTPException(status_code=404, detail="Event not found.")
            try:
                TranslationProviderEnum(translation_provider)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid translation provider")
            # Checked only when translation is on, so a booth left on a removed server can still turn it off.
            if translation_enabled and translation_provider == TranslationProviderEnum.SELF_HOSTED.value:
                if not settings.self_hosted_llm_enabled:
                    raise HTTPException(
                        status_code=400, detail="Self-hosted translation is not configured on this server"
                    )
                if not settings.self_hosted_llm_allows(translation_model):
                    raise HTTPException(status_code=400, detail="That model is not allowed for self-hosted translation")
            if translation_provider == TranslationProviderEnum.LIBRETRANSLATE.value:
                if translation_enabled and not settings.libretranslate_enabled:
                    raise HTTPException(status_code=400, detail="LibreTranslate is not configured on this server")
                if translation_model != LIBRETRANSLATE_MODEL_ID:
                    if translation_enabled:
                        raise HTTPException(status_code=400, detail="That model is not valid for LibreTranslate")
                    # Pin to the canonical id so a later turn-on doesn't trip the model check.
                    translation_model = LIBRETRANSLATE_MODEL_ID
            if (
                translation_enabled
                and translation_provider == TranslationProviderEnum.LOCAL.value
                and not settings.local_translation_allows(translation_model)
            ):
                raise HTTPException(
                    status_code=400, detail="That built-in translation model is not offered on this server"
                )
            if translation_enabled:
                _require_translatable(
                    translation_provider, translation_model, (db_booth.language_code, *translation_languages)
                )
            db_booth.translation_enabled = translation_enabled
            db_booth.translation_provider = translation_provider
            db_booth.translation_model = translation_model
            current_langs = {lang.language_code: lang for lang in db_booth.translation_languages}
            for code in translation_languages:
                if code in current_langs:
                    current_langs[code].enabled = True
                else:
                    lang_obj = pycountry.languages.get(alpha_2=code)
                    lang_name = lang_obj.name if lang_obj else code
                    db_booth.translation_languages.append(
                        BoothTranslationLanguage(
                            booth_id=db_booth.id, language_code=code, language_name=lang_name, enabled=True
                        )
                    )
            for code, lang_model in current_langs.items():
                if code not in translation_languages:
                    lang_model.enabled = False
            await session.flush()
    except TranslationLanguageError as error:
        return await _translation_form_response(request, error, event_id, room_id, booth_id)
    return safe_redirect(
        url=_booth_saved_url(request, event_id, room_id, booth_id, "translations"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/edit",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_edit_booth(request: Request, event_id: int, room_id: int, booth_id: int):
    """Update booth identity only when its translation model supports the new language.

    The language code is also the booth's live identity (its sockets, stream path and invite
    sessions), so it can't change while anyone is using the booth.
    """
    form = await request.form()
    language_name = form.get("language_name", "").strip()
    language_code_raw = form.get("language_code", "").strip()
    old_booth_key: tuple[str, int, str] | None = None
    try:
        async with get_session() as session:
            booth = await booth_in_room(session, event_id, room_id, booth_id)
            if language_name:
                booth.language_name = language_name
            if language_code_raw:
                try:
                    language_code = validate_booth_language_code(language_code_raw)
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                if language_code != booth.language_code:
                    event = await get_event_by_id(session, event_id)
                    if event is None:
                        raise HTTPException(status_code=404, detail="Event not found.")
                    old_booth_key = (event.slug, room_id, booth.language_code)
                    if _booth_in_use(make_booth_id(*old_booth_key)):
                        raise TranslationLanguageError(status_code=409, detail=BOOTH_IN_USE_MESSAGE)
                # The booth's language is what its translation model translates from.
                if language_code != booth.language_code and booth.translation_enabled:
                    _require_translatable(
                        booth.translation_provider,
                        booth.translation_model,
                        (language_code, *_enabled_codes(booth.translation_languages)),
                    )
                if language_code != booth.language_code and await _room_has_booth_language(
                    session, room_id, language_code
                ):
                    raise _duplicate_booth_language(language_code)
                if language_code != booth.language_code:
                    # The transcript so far stays under the language it was spoken in, no longer
                    # tied to this booth, so deleting the relabelled booth can't remove it (#1366).
                    await session.execute(
                        update(TranscriptSegment)
                        .where(TranscriptSegment.booth_id == booth.id, TranscriptSegment.language_code != language_code)
                        .values(booth_id=None)
                    )
                booth.language_code = language_code
            saved_code = booth.language_code
            try:
                await session.flush()
            except IntegrityError:
                raise _duplicate_booth_language(saved_code)
    except TranslationLanguageError as error:
        return await _translation_form_response(request, error, event_id, room_id, booth_id)
    if old_booth_key is not None:
        old_booth_id = make_booth_id(*old_booth_key)
        # Nobody was in it, but its chat is still in memory under the old code.
        if booths.get_booth_sync(old_booth_id) is not None and not _booth_in_use(old_booth_id):
            await booths.remove_booth(*old_booth_key)
    return safe_redirect(
        url=_booth_saved_url(request, event_id, room_id, booth_id, "settings"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/transcription-settings",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_transcription_settings(
    request: Request,
    event_id: int,
    room_id: int,
    booth_id: int,
    transcription_enabled: bool | None = Form(False),
    transcription_provider: str = Form("local"),
    transcription_model: str = Form("tiny"),
):
    async with get_session() as session:
        db_booth = await booth_in_room(session, event_id, room_id, booth_id)
        try:
            provider_enum = ProviderEnum(transcription_provider)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid transcription provider")
        if transcription_model not in ALLOWED_MODELS.get(provider_enum, set()):
            # The page keeps a saved model selectable even after it stops being supported. Turning captions
            # off must still save with it; turning them on with it gets a notice on the Captions tab.
            keeps_saved_model = (
                not transcription_enabled
                and transcription_provider == db_booth.transcription_provider
                and transcription_model == db_booth.transcription_model
            )
            if not keeps_saved_model:
                if transcription_enabled:
                    return safe_redirect(
                        url=_booth_saved_url(request, event_id, room_id, booth_id, "captions", error="model"),
                        status_code=status.HTTP_303_SEE_OTHER,
                    )
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid model '{transcription_model}' for provider '{transcription_provider}'",
                )
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        # Turning captions off must work even if the saved service lost its key, so the key and
        # external-API checks only apply when captions will be on.
        if transcription_enabled and server_unavailable_reason(transcription_provider):
            # A key cannot fix this: the server itself cannot run the service.
            return safe_redirect(
                url=_booth_saved_url(request, event_id, room_id, booth_id, "captions", error="server"),
                status_code=status.HTTP_303_SEE_OTHER,
            )
        if transcription_enabled and provider_enum != ProviderEnum.LOCAL:
            # Both are fixed on the API keys page, so say so on the Captions tab instead of showing a bare 400.
            # Name both when both are missing, so fixing one does not lead to a second refusal.
            api_off = not event.transcription_api_enabled
            no_key = not get_api_key(event, provider_enum)
            missing = "api_off_no_key" if api_off and no_key else "api_off" if api_off else "no_key" if no_key else ""
            if missing:
                return safe_redirect(
                    url=_booth_saved_url(request, event_id, room_id, booth_id, "captions", error=missing),
                    status_code=status.HTTP_303_SEE_OTHER,
                )
        old_enabled = db_booth.transcription_enabled
        old_provider = db_booth.transcription_provider
        old_model = db_booth.transcription_model
        db_booth.transcription_enabled = bool(transcription_enabled)
        db_booth.transcription_provider = transcription_provider
        db_booth.transcription_model = transcription_model
        await session.flush()
        bid = make_booth_id(event.slug, db_booth.room_id, db_booth.language_code)
        state = booths.get_booth_sync(bid)
        # Live means the stream is published (as on the booth page). An interpreter who only opened the
        # booth, or clicked Off Live, is still "active" but nothing is publishing for a worker to read.
        is_live = state is not None and state.ingest_status == "connected"
        worker = ""
        if is_live:
            worker = "kept"
            if not transcription_enabled:
                await stop_transcription_worker(bid)
                await broadcast_transcription(bid, "")
                worker = "stopped" if old_enabled else "off"
            elif (
                old_enabled != transcription_enabled
                or old_provider != transcription_provider
                or old_model != transcription_model
                # A start that failed earlier left the settings saved but no worker (or a dead one still in the
                # registry): saving again retries it. One that is shutting down is about to disappear, so it is
                # replaced too: stop_transcription_worker waits for it to finish, then a new one starts.
                or bid not in active_workers
                or active_workers[bid].state in (State.STOPPING, State.STOPPED)
            ):
                await stop_transcription_worker(bid)
                await broadcast_transcription(bid, "")
                api_key = get_api_key(event, ProviderEnum(transcription_provider))
                config = ProviderConfig(api_key=api_key)
                await asyncio.sleep(0.1)
                try:
                    await start_transcription_worker(
                        event.slug,
                        db_booth.language_code,
                        bid,
                        broadcast_transcription,
                        transcription_provider,
                        transcription_model,
                        config,
                        room_id=db_booth.room_id,
                    )
                    # The start call only schedules the worker; ffmpeg is launched right after, so wait for that.
                    worker = "restarted" if await wait_for_worker_start(bid) else "failed"
                except WorkerCapacityError:
                    logger.warning("Could not start caption worker for %s", bid, exc_info=True)
                    worker = "failed"
                except Exception:
                    # Deliberately broad (#1155): the old worker is already stopped and the settings are saved,
                    # so any start failure must show the notice, not a 500 that rolls the settings back.
                    logger.exception("Caption worker for %s failed to start", bid)
                    worker = "failed"
    return safe_redirect(
        url=_booth_saved_url(request, event_id, room_id, booth_id, "captions", worker),
        status_code=status.HTTP_303_SEE_OTHER,
    )


USER_SHOW_OPTIONS = (
    ("all", "All users"),
    ("admins", "Admins"),
    ("hosting", "Hosting access"),
    ("deactivated", "Deactivated"),
    ("unverified", "Email not verified"),
)


@router.get("/admin/users/", dependencies=[Depends(require_admin)])
async def admin_users(
    request: Request,
    page: int = 1,
    limit: int = 50,
    search: str | None = None,
    show: str = "all",
    sort_by: str = "created_at",
    sort_order: str = "desc",
):
    """Everyone with a VoxBento account, newest first, with inline access toggles (#765)."""
    search = (search or "").strip() or None
    if show not in USER_FILTERS:
        show = "all"
    if sort_by not in USER_SORT_COLUMNS:
        sort_by = "created_at"
    sort_order = "asc" if sort_order == "asc" else "desc"
    limit = min(max(limit, 1), 200)
    async with get_session() as session:
        total_users = await count_users(session, search=search, show=show)
        total_pages = max(1, math.ceil(total_users / limit))
        page = min(max(page, 1), total_pages)
        users = await list_users(
            session,
            limit=limit,
            offset=(page - 1) * limit,
            search=search,
            show=show,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        user_ids = [u.id for u in users]
        token_map = {}
        if user_ids:
            stmt = (
                select(AuthToken)
                .where(
                    AuthToken.user_id.in_(user_ids),
                    AuthToken.token_type == TOKEN_TYPE_HOSTING_INVITE,
                    AuthToken.used_at.is_(None),
                )
                .order_by(AuthToken.created_at.desc())
            )
            for tok in (await session.execute(stmt)).scalars().all():
                token_map.setdefault(tok.user_id, tok)
        active_admin_count = await count_active_admins(session)

    return templates.TemplateResponse(
        request=request,
        name="admin/user_list.html",
        context={
            "users": users,
            "total_users": total_users,
            "page": page,
            "limit": limit,
            "total_pages": total_pages,
            "search": search,
            "show": show,
            "show_options": USER_SHOW_OPTIONS,
            "sort_by": sort_by,
            "sort_order": sort_order,
            "token_map": token_map,
            "current_user_id": request.state.principal["user_id"],
            "active_admin_count": active_admin_count,
            "notice": user_notice(request),
            "is_admin": True,
            "is_event_owner": True,
            "is_room_coordinator": True,
        },
    )


async def room_in_event(session, event_id: int, room_id: int):
    """The room in the URL, or 404 when it isn't part of the event in the URL."""
    room = await get_room_by_id(session, room_id)
    if room is None or room.event_id != event_id:
        raise HTTPException(status_code=404, detail="Room not found.")
    return room


async def booth_in_room(session, event_id: int, room_id: int, booth_id: int):
    """The booth in the URL, or 404 when the room or booth isn't in the event in the URL."""
    await room_in_event(session, event_id, room_id)
    booth = await get_booth_by_id(session, booth_id)
    if booth is None or booth.event_id != event_id or booth.room_id != room_id:
        raise HTTPException(status_code=404, detail="Booth not found.")
    return booth


async def _booth_keys(
    session: AsyncSession, *, booth_id: int | None = None, room_id: int | None = None, event_id: int | None = None
) -> list[tuple[str, int, str]]:
    """``(event slug, room id, language code)`` of the booths a delete removes, read before it runs."""
    query = select(Event.slug, DBBooth.room_id, DBBooth.language_code).join(Event, Event.id == DBBooth.event_id)
    if booth_id is not None:
        query = query.where(DBBooth.id == booth_id)
    elif room_id is not None:
        query = query.where(DBBooth.room_id == room_id)
    else:
        # Deleting the event deletes its rooms, and with them every booth in those rooms.
        event_rooms = select(Room.id).where(Room.event_id == event_id)
        query = query.where((DBBooth.event_id == event_id) | DBBooth.room_id.in_(event_rooms))
    rows = await session.execute(query)
    return [(slug, room, code) for slug, room, code in rows.all()]


def invalid_role_redirect(request: Request, path: str, role: str) -> RedirectResponse:
    """Back to the form with the refused role, so the page can say why (portal.roles.assignment_error)."""
    return safe_redirect(
        url=management_url(request, f"{path}?error=invalid_role&role={urllib.parse.quote(role)}"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


def invalid_email_redirect(request: Request, path: str) -> RedirectResponse:
    """Back to the form when the email can't be used, instead of failing in User._validate_email."""
    return safe_redirect(
        url=management_url(request, f"{path}?error=invalid_email"), status_code=status.HTTP_303_SEE_OTHER
    )


def user_notice(request: Request) -> tuple[str, str] | None:
    """("success" | "error", message) for a change made without JavaScript."""
    error = request.query_params.get("error")
    if error in USER_ADMIN_ERRORS:
        return "error", USER_ADMIN_ERRORS[error]
    if error in LEGACY_USER_ERRORS:
        return "error", LEGACY_USER_ERRORS[error]
    notice = request.query_params.get("notice") or request.query_params.get("success")
    if notice in USER_NOTICES:
        return "success", USER_NOTICES[notice]
    return None


# Codes still sent by the invitation and hosting endpoints.
LEGACY_USER_ERRORS = {
    "already_host": "This person already has hosting access.",
    "already_admin": "This person is already an Admin.",
    "invalid_email": "Enter a valid email address.",
    "invite_not_found": "That invitation was not found or has expired.",
}


USER_NOTICES = {
    "hosting_on": "Hosting access granted.",
    "hosting_off": "Hosting access removed. Existing events are kept.",
    "admin_on": "This person is now an Admin.",
    "admin_off": "This person is no longer an Admin.",
    "active_on": "The account was reactivated.",
    "active_off": "The account was deactivated and signed out.",
    "deleted": "The account was deleted.",
    "invite_sent": "Invitation sent successfully.",
    "invite_resent": "Invitation resent.",
    "invite_cancelled": "Invitation cancelled.",
    "hosting_granted": "Hosting access granted.",
    "hosting_revoked": "Hosting access removed. Existing events are kept.",
}


def wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def user_action_redirect(request: Request, user_id: int, query: str) -> RedirectResponse:
    """Send a plain form post back to the page it came from."""
    referrer = request.headers.get("referer", "")
    base = f"/admin/users/{user_id}/" if f"/admin/users/{user_id}/" in referrer else "/admin/users/"
    return safe_redirect(url=f"{base}?{query}", status_code=status.HTTP_303_SEE_OTHER)


async def apply_user_access(request: Request, user_id: int, field: str, value: bool | None) -> AccessChange:
    """Run one access change for the signed-in Admin; value None flips the current state."""
    async with get_session() as session:
        actor_id = request.state.principal["user_id"]
        if value is None:
            user = await get_user_by_id(session, user_id)
            if user is None:
                raise UserAdminError("not_found", 404)
            value = not {
                "hosting": user.can_host,
                "admin": user.is_admin,
                "active": user.is_active,
                "verified": user.email_verified,
            }[field]
        change = await set_user_access(session, actor_id=actor_id, user_id=user_id, field=field, value=value)
        if change.changed:
            messages = {
                "hosting": "Hosting access was granted." if value else "Hosting access was removed.",
                "admin": "You are now an Admin." if value else "Your Admin access was removed.",
                "active": "Your account was reactivated." if value else "Your account was deactivated.",
                "verified": "Your email address was verified by an Admin."
                if value
                else "Your email verification was removed.",
            }
            notification_key = "hosting_granted" if field == "hosting" and value else "account_access"
            context = (
                {"login_url": f"{settings.public_base_url.rstrip('/')}/workspace/"}
                if notification_key == "hosting_granted"
                else {"message": messages[field], "login_url": f"{settings.public_base_url.rstrip('/')}/login"}
            )
            await queue_notification(
                session,
                notification_key,
                change.email,
                context,
                idempotency_key=f"access:{change.user_id}:{field}:{value}:{utc_now().isoformat()}",
            )
    if field in ("admin", "active") and not value:
        # Demotion or deactivation invalidates every live booth session for this
        # account. The sweep runs whenever the resulting state is demoted/inactive
        # (idempotent, does not depend on change.changed) so that retrying an
        # interrupted request still evicts live sessions. Wrapped in asyncio.shield
        # so client cancellation does not abort the revocation after commit.
        await asyncio.shield(manager.close_user_sessions(change.user_id))
    return change


@router.post("/admin/users/{user_id}/access", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_set_user_access(request: Request, user_id: int):
    """Turn hosting access, Admin or the account on or off (users list toggles and user page buttons)."""
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    form = await request.form()
    field = form.get("field")
    raw_value = form.get("value")
    if field not in USER_ACCESS_FIELDS or raw_value not in ("true", "false"):
        error = UserAdminError("invalid")
    else:
        try:
            change = await apply_user_access(request, user_id, field, raw_value == "true")
        except UserAdminError as exc:
            error = exc
        else:
            if wants_json(request):
                return JSONResponse(
                    {"ok": True, "field": change.field, "value": change.value, "message": change.message}
                )
            return user_action_redirect(request, user_id, f"notice={change.notice}")
    if wants_json(request):
        return JSONResponse({"ok": False, "detail": error.message}, status_code=error.status_code)
    return user_action_redirect(request, user_id, f"error={error.code}")


@router.post("/admin/users/invite", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
@router.post("/admin/users/invite/", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_invite_user(request: Request):
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")

    form = await request.form()
    raw_email = form.get("email", "").strip().lower()
    raw_display_name = form.get("display_name", "")

    if not raw_email or "@" not in raw_email or "." not in raw_email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Invalid email address.")
    # The name is optional, but a control-only value (e.g. a lone tab) is not "left blank".
    display_name = ""
    if not display_name_left_blank(raw_display_name) and not (
        display_name := clean_display_name(raw_display_name)
    ):
        raise HTTPException(status_code=400, detail=INVALID_DISPLAY_NAME)

    async with get_session() as session:
        user = await get_user_by_email(session, raw_email)
        if user is not None:
            if user.is_admin:
                raise HTTPException(status_code=400, detail="User is already an administrator.")
            if not user.is_active:
                raise HTTPException(status_code=400, detail="Cannot invite inactive user.")
            if user.can_host:
                accept_header = request.headers.get("accept", "")
                if "text/html" in accept_header:
                    return safe_redirect(
                        url=hosting_return_url(request, "/admin/users/", "error=already_host"),
                        status_code=status.HTTP_303_SEE_OTHER,
                    )
                raise HTTPException(status_code=400, detail="User already has hosting access.")
            target_user = user
        else:
            stub_name = display_name or raw_email.split("@")[0]
            target_user = User(
                email=raw_email,
                display_name=stub_name,
                password_hash=None,
                email_verified=False,
                can_host=False,
                is_active=True,
            )
            session.add(target_user)
            await session.flush()

        delete_stmt = select(AuthToken).where(
            AuthToken.user_id == target_user.id,
            AuthToken.token_type == TOKEN_TYPE_HOSTING_INVITE,
            AuthToken.used_at.is_(None),
        )
        existing_tokens = (await session.execute(delete_stmt)).scalars().all()
        for et in existing_tokens:
            await session.delete(et)
        await session.flush()

        raw_token = secrets.token_urlsafe(32)
        token_digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

        invite_token = await create_auth_token(
            session,
            user_id=target_user.id,
            token_type=TOKEN_TYPE_HOSTING_INVITE,
            jti=token_digest,
            expires_in_seconds=7 * 86400,
        )

        invite_url = f"{settings.public_base_url.rstrip('/')}/invite/accept/{raw_token}"
        await queue_notification(
            session,
            "hosting_invite",
            target_user.email,
            {"invite_url": invite_url, "is_existing_user": bool(target_user.password_hash)},
            expires_at=invite_token.expires_at,
            idempotency_key=f"hosting-invite:{invite_token.jti}",
            auth_token_id=invite_token.id,
        )
    return safe_redirect(
        url=hosting_return_url(request, "/admin/users/", "success=invite_sent"), status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/admin/users/{user_id}/hosting", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
@router.post("/admin/users/{user_id}/hosting/", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_toggle_user_hosting(request: Request, user_id: int):
    """Grant or remove hosting access (used by the Hosting access page)."""
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    form = await request.form()
    action = form.get("action")
    value = True if action == "grant" else False if action == "revoke" else None
    try:
        change = await apply_user_access(request, user_id, "hosting", value)
    except UserAdminError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    referrer = request.headers.get("referer", "")
    if f"/admin/users/{user_id}" in referrer:
        return safe_redirect(url=f"/admin/users/{user_id}/", status_code=status.HTTP_303_SEE_OTHER)
    outcome = f"success=hosting_{'granted' if change.value else 'revoked'}"
    return safe_redirect(
        url=hosting_return_url(request, "/admin/users/", outcome), status_code=status.HTTP_303_SEE_OTHER
    )


@router.post(
    "/admin/users/invite/{token_id}/cancel", dependencies=[Depends(require_admin), Depends(require_admin_csrf)]
)
@router.post(
    "/admin/users/invite/{token_id}/cancel/", dependencies=[Depends(require_admin), Depends(require_admin_csrf)]
)
async def admin_cancel_invite(request: Request, token_id: int):
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")

    user_id = None
    async with get_session() as session:
        tok_stmt = select(AuthToken).where(AuthToken.id == token_id, AuthToken.token_type == TOKEN_TYPE_HOSTING_INVITE)
        tok = (await session.execute(tok_stmt)).scalar_one_or_none()
        if tok:
            user_id = tok.user_id
            await session.delete(tok)

    return safe_redirect(
        url=hosting_return_url(request, "/admin/users/", "success=invite_cancelled", user_id=user_id),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/users/invite/{token_id}/resend", dependencies=[Depends(require_admin), Depends(require_admin_csrf)]
)
@router.post(
    "/admin/users/invite/{token_id}/resend/", dependencies=[Depends(require_admin), Depends(require_admin_csrf)]
)
async def admin_resend_invite(request: Request, token_id: int):
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")

    async with get_session() as session:
        tok_stmt = select(AuthToken).where(AuthToken.id == token_id, AuthToken.token_type == TOKEN_TYPE_HOSTING_INVITE)
        old_tok = (await session.execute(tok_stmt)).scalar_one_or_none()
        if old_tok is None:
            raise HTTPException(status_code=404, detail="Invitation not found.")

        user = await get_user_by_id(session, old_tok.user_id)
        if user is None or not user.is_active:
            raise HTTPException(status_code=400, detail="User is inactive or not found.")

        user_id = user.id

        await session.delete(old_tok)
        await session.flush()

        raw_token = secrets.token_urlsafe(32)
        token_digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

        invite_token = await create_auth_token(
            session,
            user_id=user_id,
            token_type=TOKEN_TYPE_HOSTING_INVITE,
            jti=token_digest,
            expires_in_seconds=7 * 86400,
        )

        invite_url = f"{settings.public_base_url.rstrip('/')}/invite/accept/{raw_token}"
        await queue_notification(
            session,
            "hosting_invite",
            user.email,
            {"invite_url": invite_url, "is_existing_user": bool(user.password_hash)},
            expires_at=invite_token.expires_at,
            idempotency_key=f"hosting-invite:{invite_token.jti}",
            auth_token_id=invite_token.id,
        )
    return safe_redirect(
        url=hosting_return_url(request, "/admin/users/", "success=invite_resent", user_id=user_id),
        status_code=status.HTTP_303_SEE_OTHER,
    )


HOSTING_ACCESS_URL = "/admin/hosting-access/"
HOSTING_REQUESTS_URL = "/admin/hosting-access/requests/"


def hosting_return_url(request: Request, default: str, query: str, user_id: int | None = None) -> str:
    """Send hosting actions taken from the Hosting access or User detail page back to it."""
    referrer = request.headers.get("referer", "")
    try:
        ref_path = urllib.parse.urlsplit(referrer).path if referrer else ""
    except ValueError:
        ref_path = ""
    if user_id is not None and ref_path == f"/admin/users/{user_id}/":
        base = f"/admin/users/{user_id}/"
    elif ref_path == HOSTING_ACCESS_URL:
        base = HOSTING_ACCESS_URL
    else:
        base = default
    return f"{base}?{query}"


@dataclass(frozen=True)
class HostingAccessEntry:
    user: User
    events_owned: int
    pending_invite: AuthToken | None


async def list_hosting_access_entries(session: AsyncSession) -> list[HostingAccessEntry]:
    """People with hosting access, then people with a pending hosting invitation."""
    hosts = (
        (
            await session.execute(
                select(User)
                .where(User.can_host.is_(True), User.is_admin.is_(False))
                .order_by(func.lower(User.display_name), User.id)
            )
        )
        .scalars()
        .all()
    )
    invites = (
        (
            await session.execute(
                select(AuthToken)
                .options(joinedload(AuthToken.user))
                .join(User, User.id == AuthToken.user_id)
                .where(
                    AuthToken.token_type == TOKEN_TYPE_HOSTING_INVITE,
                    AuthToken.used_at.is_(None),
                    AuthToken.expires_at > utc_now(),
                    User.can_host.is_(False),
                )
                .order_by(AuthToken.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    latest_invites: dict[int, AuthToken] = {}
    for tok in invites:
        latest_invites.setdefault(tok.user_id, tok)

    user_ids = [u.id for u in hosts] + list(latest_invites)
    owned_counts: dict[int, int] = {}
    if user_ids:
        rows = await session.execute(
            select(EventMembership.user_id, func.count(EventMembership.id))
            .where(EventMembership.user_id.in_(user_ids), EventMembership.role == EVENT_OWNER)
            .group_by(EventMembership.user_id)
        )
        owned_counts = dict(rows.all())

    entries = [HostingAccessEntry(user=u, events_owned=owned_counts.get(u.id, 0), pending_invite=None) for u in hosts]
    entries.extend(
        HostingAccessEntry(user=tok.user, events_owned=owned_counts.get(tok.user_id, 0), pending_invite=tok)
        for tok in latest_invites.values()
    )
    return entries


def render_hosting_access(
    request: Request,
    *,
    tab: str,
    entries: list[HostingAccessEntry],
    hosting_requests: list[HostingRequest],
):
    return templates.TemplateResponse(
        request=request,
        name="admin/hosting_access.html",
        context={
            "tab": tab,
            "entries": entries,
            "hosting_requests": hosting_requests,
            "open_hosting_requests": len(hosting_requests),
            "format_event_dates": format_event_dates,
            "decline_reason_max": DECLINE_REASON_MAX,
            "is_admin": True,
            "is_event_owner": True,
            "is_room_coordinator": True,
        },
    )


@router.get("/admin/hosting-access/", dependencies=[Depends(require_admin)])
async def admin_hosting_access(request: Request):
    """People with hosting access and pending hosting invitations (Admin only)."""
    async with get_session() as session:
        entries = await list_hosting_access_entries(session)
        hosting_requests = await list_open_hosting_requests(session)
    return render_hosting_access(request, tab="people", entries=entries, hosting_requests=hosting_requests)


@router.get("/admin/hosting-access/requests/", dependencies=[Depends(require_admin)])
async def admin_hosting_requests(request: Request):
    """Open hosting access requests, newest first (Admin only)."""
    async with get_session() as session:
        hosting_requests = await list_open_hosting_requests(session)
    return render_hosting_access(request, tab="requests", entries=[], hosting_requests=hosting_requests)


@router.post(
    "/admin/hosting-access/requests/{request_id}/grant",
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_grant_hosting_request(request: Request, request_id: int):
    """Grant hosting access to the requester and close the request."""
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")

    async with get_session() as session:
        principal = await resolve_principal(request, session)
        hosting_request = await get_hosting_request(session, request_id)
        if hosting_request is None or hosting_request.status != HOSTING_REQUEST_OPEN:
            return safe_redirect(
                url=f"{HOSTING_REQUESTS_URL}?error=request_not_found", status_code=status.HTTP_303_SEE_OTHER
            )
        user = hosting_request.user
        if not user.is_active:
            return safe_redirect(
                url=f"{HOSTING_REQUESTS_URL}?error=inactive_user", status_code=status.HTTP_303_SEE_OTHER
            )

        user.can_host = True
        user.hosting_revoked_at = None
        await close_hosting_request(
            session, hosting_request, status=HOSTING_REQUEST_GRANTED, decided_by_user_id=principal["user_id"]
        )
        pending_invites = (
            (
                await session.execute(
                    select(AuthToken).where(
                        AuthToken.user_id == user.id,
                        AuthToken.token_type == TOKEN_TYPE_HOSTING_INVITE,
                        AuthToken.used_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for tok in pending_invites:
            await session.delete(tok)
        await queue_notification(
            session,
            "hosting_granted",
            user.email,
            {"login_url": f"{settings.public_base_url.rstrip('/')}/workspace/"},
            idempotency_key=f"hosting-granted:{hosting_request.id}",
        )
        logger.info(
            "Admin %s granted hosting request %d for user %d", principal["user_id"], hosting_request.id, user.id
        )

    return safe_redirect(url=f"{HOSTING_REQUESTS_URL}?success=request_granted", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/admin/hosting-access/requests/{request_id}/decline",
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_decline_hosting_request(request: Request, request_id: int):
    """Decline a hosting request and tell the requester why."""
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")

    form = await request.form()
    reason = multi_line(form.get("reason"))
    if not reason or len(reason) > DECLINE_REASON_MAX:
        return safe_redirect(url=f"{HOSTING_REQUESTS_URL}?error=decline_reason", status_code=status.HTTP_303_SEE_OTHER)

    async with get_session() as session:
        principal = await resolve_principal(request, session)
        hosting_request = await get_hosting_request(session, request_id)
        if hosting_request is None or hosting_request.status != HOSTING_REQUEST_OPEN:
            return safe_redirect(
                url=f"{HOSTING_REQUESTS_URL}?error=request_not_found", status_code=status.HTTP_303_SEE_OTHER
            )
        await close_hosting_request(
            session,
            hosting_request,
            status=HOSTING_REQUEST_DECLINED,
            decided_by_user_id=principal["user_id"],
            decline_reason=reason,
        )
        await queue_notification(
            session,
            "hosting_request_declined",
            hosting_request.user.email,
            {"reason": reason, "account_url": f"{settings.public_base_url.rstrip('/')}/account"},
            idempotency_key=f"hosting-declined:{hosting_request.id}",
        )
        logger.info(
            "Admin %s declined hosting request %d for user %d",
            principal["user_id"],
            hosting_request.id,
            hosting_request.user_id,
        )

    return safe_redirect(url=f"{HOSTING_REQUESTS_URL}?success=request_declined", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/users/{user_id}/toggle-active", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_toggle_user_active(request: Request, user_id: int):
    """Older form endpoint: flip the account between active and deactivated."""
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    try:
        change = await apply_user_access(request, user_id, "active", None)
    except UserAdminError as exc:
        return user_action_redirect(request, user_id, f"error={exc.code}")
    return user_action_redirect(request, user_id, f"notice={change.notice}")


@router.post("/admin/users/{user_id}/delete", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_delete_user(request: Request, user_id: int):
    """Delete an account and all its roles; the form must repeat the account's email."""
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    form = await request.form()
    confirm_email = form.get("confirm_email")
    try:
        async with get_session() as session:
            deleted_email = await delete_user_account(
                session,
                actor_id=request.state.principal["user_id"],
                user_id=user_id,
                confirm_email=confirm_email if isinstance(confirm_email, str) else "",
            )
            await queue_notification(
                session,
                "account_access",
                deleted_email,
                {
                    "message": "Your VoxBento account was deleted by an administrator, with all its event roles.",
                    "login_url": settings.public_base_url.rstrip("/") + "/",
                },
                idempotency_key=f"account-deleted:{user_id}",
            )
    except UserAdminError as exc:
        return safe_redirect(url=f"/admin/users/{user_id}/?error={exc.code}", status_code=status.HTTP_303_SEE_OTHER)
    # The account and its memberships are gone; end any live booth sessions.
    await asyncio.shield(manager.close_user_sessions(user_id))
    return safe_redirect(url="/admin/users/?notice=deleted", status_code=status.HTTP_303_SEE_OTHER)


@dataclass(frozen=True)
class UserRoleRow:
    event: Event
    where: str
    role: str
    since: object


async def user_roles_and_owned_events(session: AsyncSession, user_id: int) -> tuple[list[UserRoleRow], list[Event]]:
    """Roles a person holds in events (other than owner), and the events they own."""
    rows: list[UserRoleRow] = []
    owned: list[Event] = []
    for m in await list_memberships_for_user(session, user_id):
        if m.event is None or m.event.deleted_at is not None:
            continue
        if m.role == EVENT_OWNER:
            owned.append(m.event)
        else:
            rows.append(UserRoleRow(m.event, "Whole event", role_label(m.role), m.created_at))
    for m in await list_room_memberships_for_user(session, user_id):
        if m.room and m.room.event and m.room.event.deleted_at is None:
            rows.append(UserRoleRow(m.room.event, m.room.display_name, role_label(m.role), m.created_at))
    for m in await list_booth_memberships_for_user(session, user_id):
        booth = m.booth
        if booth and booth.event and booth.event.deleted_at is None:
            room = booth.room.display_name if booth.room else ""
            where = " · ".join(part for part in (room, f"{booth.language_name} booth") if part)
            rows.append(UserRoleRow(booth.event, where, role_label(m.role), m.created_at))
    rows.sort(key=lambda r: (r.event.display_name.casefold(), r.where.casefold()))
    owned.sort(key=lambda e: e.display_name.casefold())
    return rows, owned


@router.get("/admin/users/{user_id}/", dependencies=[Depends(require_admin)])
async def admin_user_detail(request: Request, user_id: int):
    """One person's access, roles and account, with the actions Admins can take (#765)."""
    async with get_session() as session:
        user = await get_user_by_id(session, user_id)
        if not user:
            return safe_redirect(url="/admin/users/", status_code=status.HTTP_303_SEE_OTHER)
        roles, owned_events = await user_roles_and_owned_events(session, user_id)
        pending_token = None
        if not user.can_host:
            tok_stmt = (
                select(AuthToken)
                .where(
                    AuthToken.user_id == user_id,
                    AuthToken.token_type == TOKEN_TYPE_HOSTING_INVITE,
                    AuthToken.used_at.is_(None),
                )
                .order_by(AuthToken.created_at.desc())
            )
            pending_token = (await session.execute(tok_stmt)).scalars().first()
        open_request = await get_open_hosting_request(session, user_id)
        developer_account = await get_developer_account(session, user_id)
        is_last_admin = await is_last_active_admin(session, user)

    return templates.TemplateResponse(
        request=request,
        name="admin/user_detail.html",
        context={
            "user_detail": user,
            "roles": roles,
            "owned_events": owned_events,
            "pending_token": pending_token,
            "open_request": open_request,
            "developer_account": developer_account,
            "is_self": user.id == request.state.principal["user_id"],
            "is_last_admin": is_last_admin,
            "notice": user_notice(request),
            "is_admin": True,
            "is_event_owner": True,
            "is_room_coordinator": True,
        },
    )


@router.post("/admin/users/{user_id}/toggle-admin", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def admin_toggle_user_admin(request: Request, user_id: int):
    """Older form endpoint: flip Admin. Event roles are managed by each event's owners (#765)."""
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    try:
        change = await apply_user_access(request, user_id, "admin", None)
    except UserAdminError as exc:
        return user_action_redirect(request, user_id, f"error={exc.code}")
    return user_action_redirect(request, user_id, f"notice={change.notice}")


TEAM_NOTICES = {
    "added": "Added. They'll get an email with a link to sign in.",
    "updated": "Their role was updated.",
    "already": "They already have that role there.",
    "removed": "Removed from the team.",
    "resent": "Invitation sent again.",
    "link_created": "Invite link created. Copy it and send it to the interpreter.",
    "link_revoked": "Invite link revoked. It no longer works.",
}


async def render_team(
    request: Request, event_id: int, *, error: str = "", form: dict | None = None, status_code: int = 200
):
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        team = await load_team(session, event_id)
    notice = TEAM_NOTICES.get(request.query_params.get("notice", ""))
    return templates.TemplateResponse(
        request=request,
        name="admin/team.html",
        context={
            "event": event,
            "team": team,
            "role_choices": TEAM_ROLE_CHOICES,
            "booth_roles": sorted(roles_module.BOOTH_ROLES, key=lambda r: -roles_module.ROLE_RANK[r]),
            "error": error,
            "notice": notice,
            "form": form or {},
            "current_user_id": request.state.principal["user_id"],
            "public_base_url": settings.public_base_url.rstrip("/"),
            **await get_access_flags(request, event_id=event_id),
        },
        status_code=status_code,
    )


def team_redirect(request: Request, event_id: int, notice: str) -> RedirectResponse:
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/team/?notice={notice}"), status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/admin/events/{event_id}/team/", dependencies=[Depends(require_event_owner)])
async def admin_event_team(request: Request, event_id: int):
    """Everyone with a role in the event, and its invite links, managed in one place."""
    return await render_team(request, event_id)


@router.post(
    "/admin/events/{event_id}/team/add", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_team_add(request: Request, event_id: int):
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    form = await request.form()
    data = {key: str(form.get(key, "")).strip() for key in ("email", "role", "where")}
    try:
        async with get_session() as session:
            team = await load_team(session, event_id)
            place = parse_team_place(data["where"], team)
            user, changed = await add_team_member(
                session, event_id=event_id, email=data["email"], role=data["role"], place=place
            )
            event = await get_event_by_id(session, event_id)
            if changed:
                try:
                    await _send_admin_invite(
                        session, user, role_label(data["role"]), f"{place.label} at {event.display_name}", "/workspace/"
                    )
                except Exception as e:
                    logger.warning(f"Failed to send team invite email to {user.email}: {e}")
    except TeamError as exc:
        return await render_team(request, event_id, error=str(exc), form=data, status_code=400)
    return team_redirect(request, event_id, "added" if changed else "already")


@router.post(
    "/admin/events/{event_id}/team/remove", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_team_remove(request: Request, event_id: int):
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    form = await request.form()
    try:
        membership_id = int(str(form.get("membership_id", "")))
    except ValueError:
        return await render_team(request, event_id, error="That person is no longer on this team.", status_code=400)
    try:
        async with get_session() as session:
            await remove_team_assignment(
                session, event_id=event_id, level=str(form.get("level", "")), membership_id=membership_id
            )
    except TeamError as exc:
        return await render_team(request, event_id, error=str(exc), status_code=400)
    return team_redirect(request, event_id, "removed")


@router.post(
    "/admin/events/{event_id}/team/resend", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_team_resend(request: Request, event_id: int):
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    form = await request.form()
    async with get_session() as session:
        team = await load_team(session, event_id)
        member = next((m for m in team.members if str(m.user.id) == str(form.get("user_id", ""))), None)
        if member is None:
            return await render_team(request, event_id, error="That person is no longer on this team.", status_code=400)
        event = await get_event_by_id(session, event_id)
        first = member.assignments[0]
        try:
            await _send_admin_invite(
                session,
                member.user,
                role_label(first.role),
                f"{first.place.label} at {event.display_name}",
                "/workspace/",
            )
        except Exception as e:
            logger.warning(f"Failed to resend team invite email to {member.user.email}: {e}")
    return team_redirect(request, event_id, "resent")


@router.post(
    "/admin/events/{event_id}/team/links", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_team_create_link(request: Request, event_id: int):
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    form = await request.form()
    data = {key: str(form.get(key, "")).strip() for key in ("booth", "link_role", "label", "expires_hours")}
    try:
        async with get_session() as session:
            team = await load_team(session, event_id)
            await create_team_invite_link(
                session,
                team=team,
                booth_key=data["booth"],
                role=data["link_role"],
                label=data["label"],
                expires_hours=data["expires_hours"],
            )
    except TeamError as exc:
        return await render_team(request, event_id, error=str(exc), form=data, status_code=400)
    return team_redirect(request, event_id, "link_created")


@router.post(
    "/admin/events/{event_id}/team/links/revoke",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_team_revoke_link(request: Request, event_id: int):
    if not verify_same_origin(request):
        raise HTTPException(status_code=400, detail="Invalid request origin.")
    form = await request.form()
    try:
        async with get_session() as session:
            team = await load_team(session, event_id)
            await revoke_team_invite_link(session, team=team, token=str(form.get("token", "")))
    except TeamError as exc:
        return await render_team(request, event_id, error=str(exc), status_code=400)
    return team_redirect(request, event_id, "link_revoked")


@router.get("/admin/events/{event_id}/members/", dependencies=[Depends(require_event_owner)])
async def admin_event_members(request: Request, event_id: int):
    """The old Members page; everyone with a role is now on the Team page."""
    return safe_redirect(url=management_url(request, f"events/{event_id}/team/"), status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/admin/events/{event_id}/members/", dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)]
)
async def admin_add_event_member(request: Request, event_id: int):
    """Add or update an event membership assignment for a user."""
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
    form = await request.form()
    email = form.get("email", "").strip()
    role = form.get("role", "").strip()
    if role and assignment_error(role, "event"):
        return invalid_role_redirect(request, f"events/{event_id}/members/", role)
    if email and not (email := clean_email(email)):
        # The Members page now redirects to Team, so show the error there.
        return await render_team(
            request, event_id, error=INVALID_EMAIL, form={"email": form.get("email", "")}, status_code=400
        )
    if email:
        async with get_session() as session:
            event = await get_event_by_id(session, event_id)
            if event is None:
                raise HTTPException(status_code=404, detail="Event not found.")
            user = await get_user_by_email(session, email)
            if not user:
                display_name = email.split("@")[0]
                user = await create_user(session, email=email, display_name=display_name, email_verified=False)

            uid = user.id
            if role:
                try:
                    await set_event_membership(session, user_id=uid, event_id=event_id, role=role)
                    await revoke_membership_push(session, user_id=uid, level="event", target_id=event_id)
                    # Send invite
                    if event:
                        target_url = MY_EVENTS_URL
                        await _send_admin_invite(session, user, role, f"event {event.display_name}", target_url)
                except ValueError:
                    return safe_redirect(
                        url=management_url(
                            request, f"events/{event_id}/members/?error=invalid_role&role={urllib.parse.quote(role)}"
                        ),
                        status_code=status.HTTP_303_SEE_OTHER,
                    )
            else:
                memberships = await list_memberships_for_event(session, event_id)
                for m in memberships:
                    if m.user_id == uid:
                        await remove_event_membership(session, m.id)
                        await revoke_membership_push(session, user_id=uid, level="event", target_id=event_id)
                        break
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/members/"), status_code=status.HTTP_303_SEE_OTHER
    )


@router.post(
    "/admin/events/{event_id}/members/{membership_id}/invite",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_invite_event_member(request: Request, event_id: int, membership_id: int):
    """Send an invitation email to an event member."""
    async with get_session() as session:
        event = await get_event_by_id(session, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found.")
        membership = await session.scalar(
            select(EventMembership).where(EventMembership.id == membership_id, EventMembership.event_id == event_id)
        )
        if membership is None:
            raise HTTPException(status_code=404, detail="Membership not found.")
        user = await get_user_by_id(session, membership.user_id)
        if user and event:
            target_url = MY_EVENTS_URL
            await _send_admin_invite(session, user, membership.role, f"event {event.display_name}", target_url)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/members/?success=invite_sent"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/members/{membership_id}/delete",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_remove_event_member(request: Request, event_id: int, membership_id: int):
    """Remove an event membership assignment."""
    try:
        async with get_session() as session:
            event = await get_event_by_id(session, event_id)
            if event is None:
                raise HTTPException(status_code=404, detail="Event not found.")
            membership = await session.scalar(
                select(EventMembership).where(
                    EventMembership.id == membership_id,
                    EventMembership.event_id == event_id,
                )
            )
            if membership is None:
                raise HTTPException(status_code=404, detail="Membership not found.")
            await remove_team_assignment(session, event_id=event_id, level="event", membership_id=membership_id)
    except TeamError as exc:
        return await render_team(request, event_id, error=str(exc), status_code=400)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/members/"), status_code=status.HTTP_303_SEE_OTHER
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/tokens/",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_create_token(request: Request, event_id: int, room_id: int, booth_id: int):
    """Create an invite token for a booth."""
    async with get_session() as session:
        await booth_in_room(session, event_id, room_id, booth_id)
    form = await request.form()
    role = form.get("role", "").strip()
    if role and assignment_error(role, "booth"):
        return invalid_role_redirect(request, f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/", role)
    label = form.get("label", "").strip()
    expires_hours = form.get("expires_hours", "").strip()
    expires_at = None
    if expires_hours:
        try:
            expires_at = utc_now() + timedelta(hours=int(expires_hours))
        except ValueError:
            pass
    async with get_session() as session:
        await booth_in_room(session, event_id, room_id, booth_id)
        if role:
            await create_invite_token(session, booth_id=booth_id, role=role, label=label, expires_at=expires_at)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/tokens/{token_id}/revoke",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def admin_revoke_token(request: Request, event_id: int, room_id: int, booth_id: int, token_id: str):
    async with get_session() as session:
        await booth_in_room(session, event_id, room_id, booth_id)
        token = await get_invite_token(session, token_id)
        if token is None or token.booth_id != booth_id:
            raise HTTPException(status_code=404, detail="Invite link not found.")
        await revoke_invite_token(session, token_id)
    return safe_redirect(
        url=management_url(request, f"events/{event_id}/rooms/{room_id}/booths/{booth_id}/"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/api/admin/events/{event_id}/rooms/{room_id}/transcripts/{language_code}")
async def api_admin_get_transcripts(
    event_id: int,
    room_id: int,
    language_code: str,
    target_lang: str = Query(None),
    admin: bool = Depends(require_owner_or_coordinator),
):
    from sqlalchemy import select

    from portal.database import get_session

    async with get_session() as session:
        # require_owner_or_coordinator only checks access to event_id, so the room must belong to it.
        room = await get_room_by_id(session, room_id)
        if room is None or room.event_id != event_id:
            raise HTTPException(status_code=404, detail="Room not found.")

        if target_lang:
            stmt = (
                select(TranscriptTranslation)
                .join(TranscriptSegment)
                .where(
                    TranscriptSegment.room_id == room_id,
                    TranscriptSegment.language_code == language_code,
                    TranscriptTranslation.language_code == target_lang,
                )
                .order_by(TranscriptSegment.created_at)
            )
            result = await session.execute(stmt)
            translations = result.scalars().all()
            return [{"id": t.id, "text": t.text, "created_at": t.created_at.isoformat()} for t in translations]
        else:
            stmt = (
                select(TranscriptSegment)
                .where(TranscriptSegment.room_id == room_id, TranscriptSegment.language_code == language_code)
                .order_by(TranscriptSegment.created_at)
            )
            result = await session.execute(stmt)
            segments = result.scalars().all()
            return [{"id": s.id, "text": s.text, "created_at": s.created_at.isoformat()} for s in segments]


@router.post(
    "/admin/models/supertonic/trigger_download",
    dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)],
)
async def api_supertonic_trigger_download():
    from portal.tts.providers.supertonic import trigger_supertonic_download

    trigger_supertonic_download()
    return {"status": "started"}


@router.get("/admin/models/supertonic/download_progress", dependencies=[Depends(require_event_owner)])
async def api_supertonic_download_progress():
    from portal.tts.providers.supertonic import get_supertonic_download_progress

    progress = get_supertonic_download_progress()
    return progress


# ---------------------------------------------------------------------------
# Developer Accounts
# ---------------------------------------------------------------------------


@router.get("/admin/developer-accounts", include_in_schema=False, dependencies=[Depends(require_admin)])
async def admin_developer_accounts(
    request: Request,
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    from sqlalchemy.orm import selectinload

    from portal.models import DeveloperAccount

    result = await db.execute(
        select(DeveloperAccount)
        .options(selectinload(DeveloperAccount.user))
        .order_by(DeveloperAccount.created_at.desc())
    )
    accounts = result.scalars().all()

    from portal.auth import get_access_flags

    admin_flags = await get_access_flags(request)

    return templates.TemplateResponse(
        request=request,
        name="admin/developer_accounts.html",
        context={
            "user": user,
            "accounts": accounts,
            **admin_flags,
        },
    )


@router.post(
    "/api/admin/developer-accounts/{account_id}/approve",
    include_in_schema=False,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_developer_approve(
    account_id: int,
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    from datetime import datetime, timezone

    from portal.models import DeveloperAccount

    account = await db.get(DeveloperAccount, account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    account.status = "approved"
    account.reviewed_by = int(user["sub"])
    account.reviewed_at = datetime.now(timezone.utc)
    await db.flush()
    account_user = await get_user_by_id(db, account.user_id)
    if account_user is None:
        raise HTTPException(status_code=404, detail="Account user not found")
    await queue_notification(
        db,
        "developer_account",
        account_user.email,
        {
            "message": "Your developer account has been approved.",
            "login_url": f"{settings.public_base_url.rstrip('/')}/developer",
        },
        idempotency_key=f"developer-account:{account.id}:approved",
    )

    return RedirectResponse(url="/admin/developer-accounts", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/api/admin/developer-accounts/{account_id}/reject",
    include_in_schema=False,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_developer_reject(
    account_id: int,
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    from datetime import datetime, timezone

    from portal.models import DeveloperAccount

    account = await db.get(DeveloperAccount, account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    account.status = "rejected"
    account.reviewed_by = int(user["sub"])
    account.reviewed_at = datetime.now(timezone.utc)
    await db.flush()
    account_user = await get_user_by_id(db, account.user_id)
    if account_user is None:
        raise HTTPException(status_code=404, detail="Account user not found")
    await queue_notification(
        db,
        "developer_account",
        account_user.email,
        {
            "message": "Your developer account request was not approved.",
            "login_url": f"{settings.public_base_url.rstrip('/')}/developer",
        },
        idempotency_key=f"developer-account:{account.id}:rejected",
    )

    return RedirectResponse(url="/admin/developer-accounts", status_code=status.HTTP_303_SEE_OTHER)
