from __future__ import annotations

import csv
import io
import logging
import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace
from typing import Annotated, Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from portal.attendance import csv_text, local_day, rows_for_event, summarize
from portal.auth import coordinates_room, load_membership_scope, require_oauth_scope
from portal.booth_identity import (
    make_booth_id,
    make_mediamtx_path,
    validate_booth_language_code,
    validate_language_code,
)
from portal.config import settings
from portal.database import delete_room as delete_db_room
from portal.database import get_db_session
from portal.globals import booths
from portal.models import (
    DBBooth,
    Event,
    EventMembership,
    InterpreterAttendance,
    InviteToken,
    OAuthAuditLog,
    OAuthClient,
    OAuthToken,
    Room,
    RoomTranslationLanguage,
    TranscriptSegment,
    TranscriptTranslation,
    User,
    utc_now,
)
from portal.rate_limit import InMemoryRateLimiter, auth_rate_limiter
from portal.roles import EVENT_OWNER, INTERPRETER
from portal.room_setup import default_jitsi_url, language_name
from portal.routers.oauth import is_trusted_client
from portal.transcript_export_snapshot import (
    SnapshotCursor,
    SnapshotTooLargeError,
    create_snapshot,
    get_snapshot,
    normalize_utc,
    parse_snapshot_cursor,
    read_snapshot_page,
)
from portal.transcription.constants import ProviderEnum
from portal.transcription.worker import active_workers, start_transcription_worker, stop_transcription_worker
from portal.translations.constants import LIBRETRANSLATE_MODEL_ID, TranslationProviderEnum
from portal.translations.model_languages import language_support_error
from portal.websockets.revocation import end_deleted_booths, revoke_booths_for_deleted_entity

export_snapshot_limiter = InMemoryRateLimiter(max_requests=8, window_seconds=3600)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")

# Maps each EventAPIKeysUpdate field name to its corresponding encrypted
# attribute on the Event model.  Adding a new provider only requires one
# new entry here.
_API_KEY_FIELDS: list[tuple[str, str]] = [
    ("openai_api_key", "encrypted_openai_api_key"),
    ("deepgram_api_key", "encrypted_deepgram_api_key"),
    ("nvidia_api_key", "encrypted_nvidia_api_key"),
    ("elevenlabs_api_key", "encrypted_elevenlabs_api_key"),
    ("translation_openai_api_key", "encrypted_translation_openai_api_key"),
    ("openrouter_api_key", "encrypted_openrouter_api_key"),
    ("gemini_api_key", "encrypted_gemini_api_key"),
    ("anthropic_api_key", "encrypted_anthropic_api_key"),
    ("groq_api_key", "encrypted_groq_api_key"),
    ("atlascloud_api_key", "encrypted_atlascloud_api_key"),
]


async def _lock_event_for_request(db: AsyncSession, event: Event, *, write_lock: bool) -> Event | None:
    """Reload an event and serialize a mutation against concurrent deletion.

    PostgreSQL uses a row lock for mutating requests. SQLite ignores
    ``FOR UPDATE``, so it performs a guarded no-op update instead; that starts
    a write transaction and keeps the database write lock until the request
    transaction commits or rolls back.
    """
    is_sqlite = db.get_bind().dialect.name == "sqlite"

    if write_lock and is_sqlite:
        await db.execute(
            update(Event)
            .where(Event.id == event.id, Event.deleted_at.is_(None))
            .values(deleted_at=Event.deleted_at)
            .execution_options(synchronize_session=False)
        )
        # A concurrent delete may have committed while the guarded update
        # waited for SQLite's writer lock. Refresh below so the caller returns
        # the normal deleted-event 404 rather than succeeding.

    event_query = select(Event).where(Event.id == event.id).execution_options(populate_existing=True)
    if write_lock and not is_sqlite:
        event_query = event_query.with_for_update()

    result = await db.execute(event_query)
    return result.scalars().first()


async def _get_event_for_request(db: AsyncSession, event_slug: str, *, write_lock: bool) -> Event | None:
    """Load an event, acquiring the mutation lock before the first read."""
    is_sqlite = db.get_bind().dialect.name == "sqlite"

    event_query = select(Event).where(Event.slug == event_slug)
    if write_lock and is_sqlite:
        await db.execute(
            update(Event)
            .where(Event.slug == event_slug, Event.deleted_at.is_(None))
            .values(deleted_at=Event.deleted_at)
            .execution_options(synchronize_session=False)
        )
    elif write_lock:
        event_query = event_query.with_for_update()

    result = await db.execute(event_query.execution_options(populate_existing=True))
    return result.scalars().first()


async def _event_for_token(
    db: AsyncSession, token: OAuthToken, event: Event, *, lock_event: bool = False, write_lock: bool = False
) -> Event:
    """The event the token was issued for, optionally locked; 404 for any other or deleted event."""
    if lock_event:
        event = await _lock_event_for_request(db, event, write_lock=write_lock)

    if event is None or event.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

    if token.event_id != event.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")
    return event


async def _scope_unless_whole_event(db: AsyncSession, token: OAuthToken, event: Event) -> dict[str, set[int]] | None:
    """None if the token may act on the whole event (trusted client, Admin, Event owner), else the user's roles.

    Raises 403 for an inactive user.
    """
    from portal.models import User

    user = await db.get(User, token.user_id)

    # Account state is security-critical, so read it from the User row rather
    # than trusting the token: admin_toggle_user_active deactivates a user
    # without revoking their OAuth tokens, so an unexpired token outlives the
    # account unless we re-check here, ahead of every bypass below.
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User account is inactive")

    # Trusted clients manage their own RBAC
    client = await db.get(OAuthClient, token.client_id)
    if client and is_trusted_client(client) and client.status == "active":
        return None

    # Check if user is Admin
    if getattr(user, "is_admin", False):
        return None

    scope = await load_membership_scope(db, token.user_id)
    if event.id in scope["owned_event_ids"]:
        return None
    return scope


async def _verify_token_rbac(
    db: AsyncSession,
    token: OAuthToken,
    event: Event,
    room_id: int | str | None = None,
    *,
    manage: bool = False,
    lock_event: bool = False,
    write_lock: bool = False,
) -> Room | None:
    """Validate OAuth RBAC and optionally lock the event for a mutating request.

    A token whose ``event_id`` does not match ``event`` is answered with the
    same ``404 Event not found`` an unknown slug gets, for every client type,
    so that a token scoped to one event cannot be used to probe which other
    events exist (``docs/threat_model.md`` §3).

    manage=True is for creating, changing or deleting rooms and booths, which only Admins and
    Event owners may do (#757); Room coordinators pass only for live-session and read actions.
    write_lock=True serializes the request against concurrent event deletion.
    """
    event = await _event_for_token(db, token, event, lock_event=lock_event, write_lock=write_lock)

    resolved_room: Room | None = None
    if room_id is not None:
        # Check Eventyay ID first to avoid colliding with an internal autoincrement ID in the same event
        stmt = select(Room).where(Room.event_id == event.id, Room.eventyay_room_id == str(room_id))
        res = await db.execute(stmt)
        resolved_room = res.scalars().first()

        parsed_id: int | None = None
        if isinstance(room_id, int):
            parsed_id = room_id
        elif isinstance(room_id, str) and room_id.isascii() and room_id.isdecimal():
            try:
                parsed_id = int(room_id)
            except ValueError:
                parsed_id = None

        if not resolved_room and parsed_id is not None:
            resolved_room = await db.get(Room, parsed_id)
            if resolved_room and resolved_room.event_id != event.id:
                resolved_room = None

        if not resolved_room:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Room not found")

    scope = await _scope_unless_whole_event(db, token, event)
    if scope is None:
        return resolved_room

    # Room coordinators may be given per event, room or booth (#757); the room was checked above.
    if not manage and resolved_room is not None and coordinates_room(scope, resolved_room.id, event.id):
        return resolved_room

    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User lost RBAC access to this resource")


class EventResponse(BaseModel):
    id: int = Field(description="Internal database ID.")
    slug: str = Field(description="URL-safe unique event identifier.")
    display_name: str = Field(description="Human-readable event name.")
    owner_id: int | None = Field(
        default=None,
        description=(
            "User ID of the event owner resolved from EventMembership. "
            "None if no owner membership exists. "
            "If multiple owner rows exist, the lowest user_id is returned."
        ),
    )
    created_at: str = Field(description="ISO-8601 UTC creation timestamp.")


def _extract_room_id(room: Room | Any, room_id: int | str) -> int:
    if room is not None and hasattr(room, "id") and isinstance(room.id, int):
        return room.id
    if isinstance(room_id, int):
        return room_id
    if isinstance(room_id, str) and room_id.isascii() and room_id.isdecimal():
        try:
            return int(room_id)
        except ValueError:
            pass
    return getattr(room, "id", room_id)


def _validate_lang(language_code: str) -> str:
    try:
        return validate_language_code(language_code)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/events/{event_slug}", response_model=EventResponse)
async def get_event(
    event_slug: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("events:read")),
):
    """Retrieve event details by slug.

    Resource-visibility policy (``docs/threat_model.md`` §3) — every case where
    the caller may not see the event returns an identical
    ``404 {"detail": "Event not found"}``:

    * the slug does not exist,
    * the event is soft-deleted (``deleted_at`` set),
    * the event exists but the token is scoped to a different event.

    A caller therefore cannot tell "no such event" from "not yours", so a token
    for one event cannot enumerate other events. 403 is reserved for callers
    whose token *is* scoped to this event but whose user has since lost access
    (deactivated account, or no owner/coordinator membership) — they already
    know the event exists, so there is nothing left to leak.

    ``owner_id`` is resolved from ``EventMembership`` (role ``event_owner``);
    ``Event`` itself has no ``owner_id`` column.
    """
    result = await db.execute(select(Event).where(Event.slug == event_slug, Event.deleted_at.is_(None)))
    event = result.scalars().first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    await _verify_token_rbac(db, token, event, lock_event=True)

    # Lowest user_id wins so the response is stable when an event has several
    # event_owner rows. One query — do not loop over memberships here.
    owner_result = await db.execute(
        select(EventMembership.user_id)
        .where(
            EventMembership.event_id == event.id,
            EventMembership.role == EVENT_OWNER,
        )
        .order_by(EventMembership.user_id)
        .limit(1)
    )
    owner_id = owner_result.scalar_one_or_none()

    return {
        "id": event.id,
        "slug": event.slug,
        "display_name": event.display_name,
        "owner_id": owner_id,
        "created_at": event.created_at.isoformat(),
    }


@router.get("/events/{event_slug}/rooms")
async def get_rooms(
    event_slug: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("events:read", "rooms:read")),
):
    result = await db.execute(select(Event).where(Event.slug == event_slug, Event.deleted_at.is_(None)))
    event = result.scalars().first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    event = await _event_for_token(db, token, event, lock_event=True)
    scope = await _scope_unless_whole_event(db, token, event)
    if scope is not None and event.id not in scope["coordinated_event_ids"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User lost RBAC access to this resource")

    room_result = await db.execute(select(Room).where(Room.event_id == event.id))
    rooms = room_result.scalars().all()
    if scope is not None:
        # A Room coordinator's app lists only the rooms they coordinate (#757).
        rooms = [r for r in rooms if coordinates_room(scope, r.id, event.id)]

    return [
        {
            "id": r.id,
            "display_name": r.display_name,
            "created_at": r.created_at.isoformat(),
        }
        for r in rooms
    ]


class EventCreate(BaseModel):
    slug: str
    name: str
    organizer_emails: list[str] = Field(default_factory=list)

    @field_validator("organizer_emails")
    @classmethod
    def validate_organizer_emails(cls, v: list[str]) -> list[str]:
        cleaned = []
        for e in v:
            val = e.strip().lower()
            if not val:
                continue
            if "@" not in val or "." not in val.split("@")[-1] or val.startswith("@") or val.endswith("."):
                raise ValueError(f"Invalid organizer email address: {e}")
            cleaned.append(val)
        return cleaned


async def _ensure_event_memberships(
    db: AsyncSession, event_id: int, user_id: int | None, organizer_emails: list[str]
) -> None:
    from sqlalchemy.exc import IntegrityError

    from portal.models import EventMembership, User

    async def _upsert_member(uid: int, role: str = EVENT_OWNER) -> None:
        try:
            async with db.begin_nested():
                mem_res = await db.execute(
                    select(EventMembership).where(
                        EventMembership.user_id == uid,
                        EventMembership.event_id == event_id,
                    )
                )
                existing = mem_res.scalars().first()
                if existing:
                    if existing.role != role:
                        existing.role = role
                else:
                    db.add(EventMembership(user_id=uid, event_id=event_id, role=role))
                await db.flush()
        except IntegrityError:
            try:
                async with db.begin_nested():
                    mem_res = await db.execute(
                        select(EventMembership).where(
                            EventMembership.user_id == uid,
                            EventMembership.event_id == event_id,
                        )
                    )
                    existing = mem_res.scalars().first()
                    if existing and existing.role != role:
                        existing.role = role
                        await db.flush()
            except IntegrityError:
                pass

    if user_id:
        await _upsert_member(user_id, EVENT_OWNER)

    for email_raw in organizer_emails:
        email = email_raw.strip().lower()
        if not email or "@" not in email:
            continue
        user_res = await db.execute(select(User).where(User.email == email))
        user_obj = user_res.scalars().first()
        if not user_obj:
            try:
                async with db.begin_nested():
                    user_obj = User(
                        email=email,
                        display_name=email.split("@")[0],
                        is_active=True,
                        email_verified=False,
                    )
                    db.add(user_obj)
                    await db.flush()
            except IntegrityError:
                user_res = await db.execute(select(User).where(User.email == email))
                user_obj = user_res.scalars().first()

        if user_obj:
            await _upsert_member(user_obj.id, EVENT_OWNER)


@router.post("/events/", status_code=status.HTTP_201_CREATED)
async def create_event(
    request: Request,
    payload: EventCreate,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("events:write")),
):
    """Create an event or update an existing active event's memberships."""
    client_ip = request.client.host if request.client else "unknown"
    if await auth_rate_limiter.is_rate_limited(f"create_event_{client_ip}"):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many requests")

    from portal.booth_identity import validate_event_slug

    try:
        slug = validate_event_slug(payload.slug)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    existing_event = await _get_event_for_request(db, slug, write_lock=True)

    if existing_event is not None:
        if existing_event.deleted_at is not None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

        if token.event_id == existing_event.id:
            await _verify_token_rbac(db, token, existing_event, manage=True)
        else:
            # Outside the token's scope only a current owner passes, e.g. retrying a creation.
            user = await db.get(User, token.user_id)
            owner_membership = await db.scalar(
                select(EventMembership.id).where(
                    EventMembership.user_id == token.user_id,
                    EventMembership.event_id == existing_event.id,
                    EventMembership.role == EVENT_OWNER,
                )
            )
            if user is None or not user.is_active or owner_membership is None:
                raise HTTPException(status_code=403, detail="Not authorized to manage memberships for this event.")

        # Update the display name if the event already exists (e.g. from OAuth auto-provisioning)
        if existing_event.display_name != payload.name:
            existing_event.display_name = payload.name
            db.add(existing_event)
            await db.flush()
        await _ensure_event_memberships(db, existing_event.id, token.user_id, payload.organizer_emails)
        return {"id": existing_event.id, "slug": existing_event.slug, "name": existing_event.display_name}
    else:
        # A retained token must not bootstrap new ownership after its grant loses access.
        authorizing_event = await db.get(Event, token.event_id)
        if authorizing_event is None:
            raise HTTPException(status_code=404, detail="Event not found")
        await _verify_token_rbac(db, token, authorizing_event, manage=True, lock_event=True, write_lock=True)

        event = Event(slug=slug, display_name=payload.name)
        db.add(event)
        await db.flush()

        # The organizer becomes owner; the app's developer gets no automatic
        # access (#757). The organizer can add them as a member if they want help.
        await _ensure_event_memberships(db, event.id, token.user_id, payload.organizer_emails)

        action = "event.created"
        status_code_ret = status.HTTP_201_CREATED

    audit = OAuthAuditLog(
        token_id=token.id,
        client_id=token.client_id,
        action=action,
        request_path="/api/v1/events/",
        status_code=status_code_ret,
    )
    db.add(audit)
    await db.flush()

    return {"status": "success", "event_slug": event.slug}


@router.delete("/events/{event_slug}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_event(
    event_slug: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("events:write")),
):
    event = await _get_event_for_request(db, event_slug, write_lock=True)
    if not event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

    await _verify_token_rbac(db, token, event, lock_event=True, write_lock=True)

    active_booths = await booths.list_booths_for_event(event_slug)
    has_active_session = any(b.get("ingest_status") == "connected" for b in active_booths)
    if has_active_session:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Cannot delete event while active booths are running."
        )

    # A worker started from the booth row alone has no booth in memory, so read the rows too.
    event_booth_keys = {(b["room_id"], b["language_code"]) for b in active_booths} | {
        (room_id, code)
        for room_id, code in await db.execute(
            select(DBBooth.room_id, DBBooth.language_code).where(DBBooth.event_id == event.id)
        )
    }
    await revoke_booths_for_deleted_entity(db, level="event", target_id=event.id)
    event.deleted_at = datetime.now(timezone.utc)

    audit = OAuthAuditLog(
        token_id=token.id,
        client_id=token.client_id,
        action="event.deleted",
        request_path=f"/api/v1/events/{event_slug}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    db.add(audit)
    # Commit first, so a failed delete leaves the booths running.
    await db.commit()
    await end_deleted_booths((event_slug, room_id, code) for room_id, code in event_booth_keys)
    return None


class RoomUpsert(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    room_id: int | None = Field(
        None, description="Link this room, made in VoxBento and not linked yet, instead of creating a new one."
    )
    description: str | None = Field(None, max_length=1000)
    enabled: bool | None = None
    target_languages: list[str] | None = None
    enable_transcription: bool | None = None
    transcription_provider: ProviderEnum | None = Field(None)
    transcription_model: str | None = Field(None, max_length=40)
    source_language: str | None = Field(None, max_length=10)
    enable_translation: bool | None = None
    translation_provider: str | None = Field(None, max_length=50)
    translation_model: str | None = Field(None, max_length=100)

    @field_validator(
        "transcription_provider",
        "transcription_model",
        "source_language",
        "translation_provider",
        "translation_model",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v):
        if v == "":
            return None
        return v

    @field_validator("target_languages")
    @classmethod
    def check_language_codes(cls, codes: list[str] | None) -> list[str] | None:
        if codes is None:
            return None
        validated = []
        for code in codes:
            normalised = validate_language_code(code)
            if normalised == "floor":
                raise ValueError("'floor' is not a valid booth language for a room.")
            validated.append(normalised)
        return validated


def _sync_floor_transcription_settings(room: Room, payload_dict: dict) -> None:
    """Apply floor transcription configuration and source language to the room instance."""
    if "enable_transcription" in payload_dict and payload_dict["enable_transcription"] is not None:
        room.floor_transcription_enabled = payload_dict["enable_transcription"]
    if "transcription_provider" in payload_dict:
        val = payload_dict["transcription_provider"]
        room.floor_transcription_provider = getattr(val, "value", val) or "local"
    if "transcription_model" in payload_dict:
        room.floor_transcription_model = payload_dict["transcription_model"] or "tiny"
    if "source_language" in payload_dict:
        room.floor_language_code = payload_dict["source_language"]


def _sync_floor_translation_settings(room: Room, payload_dict: dict) -> None:
    """Apply floor translation configuration to the room instance."""
    if "enable_translation" in payload_dict and payload_dict["enable_translation"] is not None:
        room.floor_translation_enabled = payload_dict["enable_translation"]
    if "translation_provider" in payload_dict:
        room.floor_translation_provider = payload_dict["translation_provider"]
    if "translation_model" in payload_dict:
        room.floor_translation_model = payload_dict["translation_model"]


def _check_server_translation(payload_dict: dict, room: Room | None) -> None:
    """Reject self-hosted or built-in translation this server can't run, before anything is written.

    An explicit model must be on the server's allow list; when the model is left out, the room keeps
    an allowed model it already has or gets the default one. An update that turns translation off is
    never rejected, so it still works after the server or a model is removed.
    """
    if not {"translation_provider", "translation_model", "enable_translation"} & payload_dict.keys():
        return
    if payload_dict.get("enable_translation") is False:
        return
    current_provider = room.floor_translation_provider if room else None
    provider = payload_dict.get("translation_provider", current_provider)
    if provider == TranslationProviderEnum.SELF_HOSTED.value:
        if not settings.self_hosted_llm_enabled:
            raise HTTPException(status_code=422, detail="Self-hosted translation is not configured on this server")
        allows, model_or_default, name = (
            settings.self_hosted_llm_allows,
            settings.self_hosted_llm_model_or_default,
            "self-hosted",
        )
    elif provider == TranslationProviderEnum.LOCAL.value:
        if not settings.local_translation_model_list:
            raise HTTPException(status_code=422, detail="Built-in translation is not offered on this server")
        allows, model_or_default, name = (
            settings.local_translation_allows,
            settings.local_translation_model_or_default,
            "built-in",
        )
    else:
        return
    model = payload_dict.get("translation_model")
    if model is not None:
        if not allows(model):
            raise HTTPException(status_code=422, detail=f"translation_model is not allowed for {name} translation")
        return
    payload_dict["translation_model"] = model_or_default(room.floor_translation_model if room else None)


def _check_libretranslate(payload_dict: dict, room: Room | None) -> None:
    """Reject LibreTranslate when it isn't configured, before anything is written.

    An update that turns translation off is never rejected, so it still works after the
    server setting is removed.
    """
    if not {"translation_provider", "translation_model", "enable_translation"} & payload_dict.keys():
        return
    current_provider = room.floor_translation_provider if room else None
    if payload_dict.get("translation_provider", current_provider) != TranslationProviderEnum.LIBRETRANSLATE.value:
        return
    disabling = payload_dict.get("enable_translation") is False
    if not disabling and not settings.libretranslate_enabled:
        raise HTTPException(status_code=422, detail="LibreTranslate is not configured on this server")
    model = payload_dict.get("translation_model")
    if model is not None and model != LIBRETRANSLATE_MODEL_ID:
        if disabling:
            # Normalize so a later request that turns translation back on isn't rejected.
            payload_dict["translation_model"] = LIBRETRANSLATE_MODEL_ID
            return
        raise HTTPException(status_code=422, detail="translation_model is not valid for LibreTranslate")
    # Pin the one valid model when the caller left it out or sent the default.
    payload_dict["translation_model"] = LIBRETRANSLATE_MODEL_ID


_TRANSLATION_SETUP_FIELDS = {
    "translation_provider",
    "translation_model",
    "enable_translation",
    "source_language",
    "target_languages",
}


async def _check_translation_languages(db: AsyncSession, payload_dict: dict, room: Room | None) -> None:
    """Reject a translation model that cannot handle the room's languages, before anything is written.

    Looks at the room as it will be once the update is applied. Only an update that changes
    the translation setup is checked, and never one that leaves translation off, so a sync
    that re-sends a room saved before this rule keeps working until its setup changes.
    """
    if not _TRANSLATION_SETUP_FIELDS & payload_dict.keys():
        return

    saved_targets: list[str] = []
    if room is not None:
        rows = await db.scalars(
            select(RoomTranslationLanguage.language_code).where(
                RoomTranslationLanguage.room_id == room.id, RoomTranslationLanguage.enabled.is_(True)
            )
        )
        saved_targets = list(rows)
    before = (
        bool(room and room.floor_translation_enabled),
        room.floor_translation_provider if room else None,
        room.floor_translation_model if room else None,
        room.floor_language_code if room else None,
        sorted(saved_targets),
    )

    def after(field: str, current):
        """The proposed value from payload_dict, or the current value when omitted or null."""
        value = payload_dict.get(field)
        return current if value is None else value

    targets = payload_dict.get("target_languages")
    proposed = (
        after("enable_translation", before[0]),
        payload_dict["translation_provider"] if "translation_provider" in payload_dict else before[1],
        payload_dict["translation_model"] if "translation_model" in payload_dict else before[2],
        payload_dict["source_language"] if "source_language" in payload_dict else before[3],
        before[4] if targets is None else sorted(set(targets)),
    )
    if not proposed[0] or (room is not None and proposed == before):
        return
    error = language_support_error(proposed[1], proposed[2], (proposed[3], *proposed[4]))
    if error:
        raise HTTPException(status_code=422, detail=error)


def _apply_room_settings(room: Room, payload_dict: dict) -> None:
    """Apply display name, floor transcription, and floor translation settings to the room."""
    if "name" in payload_dict and payload_dict["name"] is not None:
        room.display_name = payload_dict["name"]
    _sync_floor_transcription_settings(room, payload_dict)
    _sync_floor_translation_settings(room, payload_dict)


async def _create_or_update_base_room(
    db: AsyncSession,
    event: Event,
    eventyay_room_id: str,
    payload_dict: dict,
) -> tuple[Room, str, int]:
    """Create or update the base room while preserving upsert and concurrency transaction semantics."""
    room_res = await db.execute(
        select(Room).where(Room.event_id == event.id, Room.eventyay_room_id == eventyay_room_id)
    )
    room = room_res.scalars().first()
    if room is None and payload_dict.get("room_id") is not None:
        room = await db.scalar(
            select(Room).where(
                Room.id == payload_dict["room_id"], Room.event_id == event.id, Room.eventyay_room_id.is_(None)
            )
        )
        if room is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No unlinked room with this ID")
        room.eventyay_room_id = eventyay_room_id

    _check_server_translation(payload_dict, room)
    _check_libretranslate(payload_dict, room)
    await _check_translation_languages(db, payload_dict, room)

    if room:
        _apply_room_settings(room, payload_dict)
        return room, "room.updated", status.HTTP_200_OK

    # Require name for creation
    if "name" not in payload_dict or not payload_dict["name"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="name is required to create a new room")

    from sqlalchemy.exc import IntegrityError

    try:
        async with db.begin_nested():
            room = Room(
                event_id=event.id,
                eventyay_room_id=eventyay_room_id,
                display_name=payload_dict["name"],
            )
            _apply_room_settings(room, payload_dict)
            db.add(room)
            await db.flush()
            # The meeting is named after the room's id, which exists only now.
            room.jitsi_url = default_jitsi_url(event.slug, room.id, room.display_name)
    except IntegrityError:
        room_res = await db.execute(
            select(Room).where(Room.event_id == event.id, Room.eventyay_room_id == eventyay_room_id)
        )
        room = room_res.scalars().first()
        if not room:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to upsert room")
        _apply_room_settings(room, payload_dict)
        return room, "room.updated", status.HTTP_200_OK

    return room, "room.created", status.HTTP_201_CREATED


async def _delete_removed_languages_and_booths(
    db: AsyncSession,
    event: Event,
    room: Room,
    eventyay_room_id: str,
    requested_langs: set[str],
    existing_booths: dict[str, DBBooth],
    existing_langs: dict[str, RoomTranslationLanguage],
    token: OAuthToken,
) -> list[str]:
    """Delete unrequested booths and languages, enforcing active-session safety checks.

    Returns the removed language codes; the caller ends their sessions, media and transcription after the commit.
    """
    from portal.globals import booths

    # Safe Delete Removed Booths & Languages
    removed_booths = [(code, b) for code, b in existing_booths.items() if code not in requested_langs]
    # Active Session Guard — checked and removed in one locked step, before any cleanup
    live_code = await booths.remove_idle_booths(event.slug, room.id, [code for code, _ in removed_booths])
    if live_code is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot remove language '{live_code}' while it has an active session running.",
        )
    for code, b in removed_booths:
        await db.delete(b)
        db.add(
            OAuthAuditLog(
                token_id=token.id,
                client_id=token.client_id,
                action="booth.deleted",
                request_path=f"/api/v1/events/{event.slug}/rooms/{eventyay_room_id}/booths/{code}",
                status_code=status.HTTP_200_OK,
            )
        )

    for code, rl in existing_langs.items():
        if code not in requested_langs:
            await db.delete(rl)

    return [code for code, _ in removed_booths]


async def _create_missing_languages_and_booths(
    db: AsyncSession,
    event: Event,
    room: Room,
    eventyay_room_id: str,
    requested_langs: set[str],
    existing_booths: dict[str, DBBooth],
    existing_langs: dict[str, RoomTranslationLanguage],
    token: OAuthToken,
) -> None:
    """Create missing translation languages and booths inside savepoints."""
    from sqlalchemy.exc import IntegrityError

    # Create Missing Booths & Languages
    for code in requested_langs:
        if code not in existing_langs:
            try:
                async with db.begin_nested():
                    db.add(
                        RoomTranslationLanguage(room_id=room.id, language_code=code, language_name=language_name(code))
                    )
                    await db.flush()
            except IntegrityError:
                pass

        if code not in existing_booths:
            try:
                async with db.begin_nested():
                    new_booth = DBBooth(
                        room_id=room.id, language_code=code, event_id=event.id, language_name=language_name(code)
                    )
                    db.add(new_booth)
                    db.add(
                        OAuthAuditLog(
                            token_id=token.id,
                            client_id=token.client_id,
                            action="booth.created",
                            request_path=f"/api/v1/events/{event.slug}/rooms/{eventyay_room_id}/booths/{code}",
                            status_code=status.HTTP_201_CREATED,
                        )
                    )
                    await db.flush()
            except IntegrityError:
                pass


async def _sync_target_languages_and_booths(
    db: AsyncSession,
    event: Event,
    room: Room,
    eventyay_room_id: str,
    requested_langs: set[str],
    token: OAuthToken,
) -> list[str]:
    """Reconcile requested target languages with the room's persisted booths and translation languages.

    Returns the removed language codes.
    """
    lang_res = await db.execute(select(RoomTranslationLanguage).where(RoomTranslationLanguage.room_id == room.id))
    existing_langs = {rl.language_code: rl for rl in lang_res.scalars().all()}

    booth_res = await db.execute(select(DBBooth).where(DBBooth.room_id == room.id))
    existing_booths = {b.language_code: b for b in booth_res.scalars().all()}

    removed_codes = await _delete_removed_languages_and_booths(
        db, event, room, eventyay_room_id, requested_langs, existing_booths, existing_langs, token
    )
    await _create_missing_languages_and_booths(
        db, event, room, eventyay_room_id, requested_langs, existing_booths, existing_langs, token
    )
    return removed_codes


async def _build_booths_response(db: AsyncSession, event_slug: str, room_id: int) -> list[dict[str, str | bool]]:
    """Build the canonical booth response list with WHEP and WHIP URLs."""
    from portal.booth_identity import make_mediamtx_path
    from portal.config import settings

    final_booth_res = await db.execute(select(DBBooth).where(DBBooth.room_id == room_id))
    final_booths = final_booth_res.scalars().all()

    returned_booths = []
    try:
        for b in final_booths:
            whip_path = make_mediamtx_path(event_slug, room_id, b.language_code)
            whep_url = f"{settings.mediamtx_whip_base}/{whip_path}/whep"
            state = booths.get_booth_sync(make_booth_id(event_slug, room_id, b.language_code))
            is_live = state is not None and state.ingest_status == "connected"
            returned_booths.append(
                {"language": b.language_code, "whip_path": whip_path, "whep_url": whep_url, "is_live": is_live}
            )
    except Exception:
        logger.exception("Error generating canonical WHEP URLs")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error")

    return returned_booths


@router.get("/events/{event_slug}/rooms/{eventyay_room_id}")
async def get_room(
    event_slug: str,
    eventyay_room_id: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("rooms:read", "rooms:write")),
):
    """Return a room with the settings ``PUT`` accepts, so an app can see what was changed here.

    ``is_live`` says whether listeners get an interpreter or captions right now.
    """
    event = await db.scalar(select(Event).where(Event.slug == event_slug, Event.deleted_at.is_(None)))
    if not event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")
    room = await _verify_token_rbac(db, token, event, eventyay_room_id, lock_event=True)
    # The check above also accepts the internal ID, which can be another room's eventyay ID.
    if room.eventyay_room_id != eventyay_room_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Room not found")

    booth_codes = (await db.scalars(select(DBBooth.language_code).where(DBBooth.room_id == room.id))).all()
    translation_codes = await db.scalars(
        select(RoomTranslationLanguage.language_code).where(
            RoomTranslationLanguage.room_id == room.id, RoomTranslationLanguage.enabled.is_(True)
        )
    )
    returned_booths = await _build_booths_response(db, event.slug, room.id)
    captioned = (make_booth_id(event.slug, room.id, code) for code in (*booth_codes, "floor"))
    return {
        "room_id": room.id,
        "eventyay_room_id": room.eventyay_room_id,
        "name": room.display_name,
        "target_languages": sorted({*booth_codes, *translation_codes}),
        "enable_transcription": room.floor_transcription_enabled,
        "transcription_provider": room.floor_transcription_provider,
        "transcription_model": room.floor_transcription_model,
        "source_language": room.floor_language_code,
        "enable_translation": room.floor_translation_enabled,
        "translation_provider": room.floor_translation_provider,
        "translation_model": room.floor_translation_model,
        "is_live": any(b["is_live"] for b in returned_booths) or any(bid in active_workers for bid in captioned),
        "booths": returned_booths,
    }


@router.put("/events/{event_slug}/rooms/{eventyay_room_id}")
async def upsert_room(
    event_slug: str,
    eventyay_room_id: str,
    payload: RoomUpsert,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("rooms:write")),
):
    """Create or update a room after validating its resulting translation configuration."""
    event = await _get_event_for_request(db, event_slug, write_lock=True)
    if not event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

    await _verify_token_rbac(db, token, event, manage=True, lock_event=True, write_lock=True)

    payload_dict = payload.model_dump(exclude_unset=True)
    room, action, status_code_ret = await _create_or_update_base_room(db, event, eventyay_room_id, payload_dict)

    removed_codes: list[str] = []
    if "target_languages" in payload_dict and payload_dict["target_languages"] is not None:
        requested_langs = set(payload_dict["target_languages"])
        removed_codes = await _sync_target_languages_and_booths(
            db, event, room, eventyay_room_id, requested_langs, token
        )

    # Audit Logging
    audit = OAuthAuditLog(
        token_id=token.id,
        client_id=token.client_id,
        action=action,
        request_path=f"/api/v1/events/{event_slug}/rooms/{eventyay_room_id}",
        status_code=status_code_ret,
    )
    db.add(audit)

    await db.flush()

    returned_booths = await _build_booths_response(db, event.slug, room.id)

    # Commit first, so a failed update leaves the removed booths' sessions, media and transcription running.
    await db.commit()
    # A join before the commit can bring a removed booth back in memory, so clear it again.
    await end_deleted_booths((event_slug, room.id, code) for code in removed_codes)
    return {"status": "success", "room_id": room.id, "booths": returned_booths}


@router.delete("/events/{event_slug}/rooms/{eventyay_room_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_room(
    event_slug: str,
    eventyay_room_id: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("rooms:write")),
):
    event = await _get_event_for_request(db, event_slug, write_lock=True)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    await _verify_token_rbac(db, token, event, manage=True, lock_event=True, write_lock=True)

    room_res = await db.execute(
        select(Room).where(Room.event_id == event.id, Room.eventyay_room_id == eventyay_room_id)
    )
    room = room_res.scalars().first()
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    room_booths = [b for b in await booths.list_booths_for_event(event_slug) if b["room_id"] == room.id]

    has_active_session = any(b.get("ingest_status") == "connected" for b in room_booths)
    if has_active_session:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Cannot delete room while active booths are running."
        )

    # Every booth in the room goes with it, including one another event placed there.
    room_booth_keys = (
        await db.execute(
            select(Event.slug, DBBooth.language_code)
            .join(Event, Event.id == DBBooth.event_id)
            .where(DBBooth.room_id == room.id)
        )
    ).all()
    await revoke_booths_for_deleted_entity(db, level="room", target_id=room.id)
    await delete_db_room(db, room.id)

    audit = OAuthAuditLog(
        token_id=token.id,
        client_id=token.client_id,
        action="room.deleted",
        request_path=f"/api/v1/events/{event_slug}/rooms/{eventyay_room_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    db.add(audit)
    await db.commit()
    await end_deleted_booths(
        (booth_event_slug, room.id, language_code) for booth_event_slug, language_code in room_booth_keys
    )
    return None


@router.patch("/events/{event_slug}/rooms/{room_id}/settings")
async def patch_room_settings(
    event_slug: str,
    room_id: int | str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("rooms:write")),
):
    """Update room settings for an event."""
    event = await _get_event_for_request(db, event_slug, write_lock=True)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    await _verify_token_rbac(db, token, event, room_id, manage=True, lock_event=True, write_lock=True)
    return {"status": "success"}


@router.get("/events/{event_slug}/rooms/{room_id}/booths")
async def list_booths(
    event_slug: str,
    room_id: int | str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("booths:read")),
):
    """List all booths associated with a room in an event."""
    result = await db.execute(select(Event).where(Event.slug == event_slug, Event.deleted_at.is_(None)))
    event = result.scalars().first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    room = await _verify_token_rbac(db, token, event, room_id, lock_event=True)
    target_room_id = _extract_room_id(room, room_id)

    result = await db.execute(select(DBBooth).where(DBBooth.room_id == target_room_id, DBBooth.event_id == event.id))
    booths_list = result.scalars().all()

    return [
        {
            "id": b.id,
            "language_code": b.language_code,
            "whip_path": make_mediamtx_path(event.slug, target_room_id, b.language_code),
            "created_at": b.created_at.isoformat(),
        }
        for b in booths_list
    ]


@router.get("/events/{event_slug}/rooms/{room_id}/booths/{language_code}")
async def get_booth(
    event_slug: str,
    room_id: int | str,
    language_code: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("booths:read")),
):
    """Retrieve details and WHIP endpoint for a specific booth in a room."""
    result = await db.execute(select(Event).where(Event.slug == event_slug))
    event = result.scalars().first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    room = await _verify_token_rbac(db, token, event, room_id, lock_event=True)
    target_room_id = _extract_room_id(room, room_id)
    language_code = _validate_lang(language_code)

    result = await db.execute(
        select(DBBooth).where(
            DBBooth.room_id == target_room_id, DBBooth.language_code == language_code, DBBooth.event_id == event.id
        )
    )
    booth = result.scalars().first()
    if not booth:
        raise HTTPException(status_code=404, detail="Booth not found")

    return {
        "id": booth.id,
        "language_code": booth.language_code,
        "whip_path": make_mediamtx_path(event.slug, target_room_id, booth.language_code),
        "created_at": booth.created_at.isoformat(),
    }


@router.post("/events/{event_slug}/rooms/{room_id}/booths/{language_code}")
async def create_booth(
    event_slug: str,
    room_id: int | str,
    language_code: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("booths:write")),
):
    """Create a new language booth for a room within an event."""
    event = await _get_event_for_request(db, event_slug, write_lock=True)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    room = await _verify_token_rbac(db, token, event, room_id, manage=True, lock_event=True, write_lock=True)
    target_room_id = _extract_room_id(room, room_id)
    try:
        language_code = validate_booth_language_code(language_code)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    result = await db.execute(
        select(DBBooth).where(DBBooth.room_id == target_room_id, DBBooth.language_code == language_code)
    )
    if result.scalars().first():
        raise HTTPException(status_code=409, detail="Booth already exists")

    booth = DBBooth(
        room_id=target_room_id,
        language_code=language_code,
        event_id=event.id,
        language_name=language_name(language_code),
    )
    db.add(booth)
    await db.flush()

    whip_path = make_mediamtx_path(event.slug, target_room_id, language_code)
    return {"status": "success", "booth_id": booth.id, "whip_path": whip_path}


@router.delete("/events/{event_slug}/rooms/{room_id}/booths/{language_code}")
async def delete_booth_endpoint(
    event_slug: str,
    room_id: int | str,
    language_code: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("booths:write")),
):
    """Delete a language booth from a room and revoke active connections."""
    event = await _get_event_for_request(db, event_slug, write_lock=True)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    room = await _verify_token_rbac(db, token, event, room_id, manage=True, lock_event=True, write_lock=True)
    target_room_id = _extract_room_id(room, room_id)
    language_code = _validate_lang(language_code)

    result = await db.execute(
        select(DBBooth).where(
            DBBooth.room_id == target_room_id, DBBooth.language_code == language_code, DBBooth.event_id == event.id
        )
    )
    booth = result.scalars().first()
    if not booth:
        raise HTTPException(status_code=404, detail="Booth not found")

    from portal.database import delete_booth

    await revoke_booths_for_deleted_entity(db, level="booth", target_id=booth.id)
    await delete_booth(db, booth.id)
    await db.commit()
    await end_deleted_booths([(event_slug, target_room_id, language_code)])
    return {"status": "deleted"}


@router.post("/events/{event_slug}/rooms/{room_id}/booths/{language_code}/transcription/start")
async def start_transcription(
    event_slug: str,
    room_id: int | str,
    language_code: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("sessions:manage")),
):
    """Start transcription worker for a specific booth in a room."""
    event = await _get_event_for_request(db, event_slug, write_lock=True)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    room = await _verify_token_rbac(db, token, event, room_id, lock_event=True, write_lock=True)
    target_room_id = _extract_room_id(room, room_id)
    language_code = _validate_lang(language_code)

    booth_id = make_booth_id(event_slug, target_room_id, language_code)

    # Actually start transcription using the registry
    if booth_id not in booths:
        raise HTTPException(status_code=400, detail="Booth not active in memory")

    # We call the real worker
    await start_transcription_worker(booth_id, event.id)

    return {"status": "started", "booth_id": booth_id}


@router.post("/events/{event_slug}/rooms/{room_id}/booths/{language_code}/transcription/stop")
async def stop_transcription(
    event_slug: str,
    room_id: int | str,
    language_code: str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("sessions:manage")),
):
    """Stop active transcription worker for a specific booth in a room."""
    event = await _get_event_for_request(db, event_slug, write_lock=True)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    room = await _verify_token_rbac(db, token, event, room_id, lock_event=True, write_lock=True)
    target_room_id = _extract_room_id(room, room_id)
    language_code = _validate_lang(language_code)

    booth_id = make_booth_id(event_slug, target_room_id, language_code)
    await stop_transcription_worker(booth_id)
    return {"status": "stopped", "booth_id": booth_id}


@router.get("/events/{event_slug}/rooms/{room_id}/status")
async def get_transcription_status(
    event_slug: str,
    room_id: int | str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("sessions:read")),
):
    """Retrieve current transcription and activity status for all booths in a room."""
    result = await db.execute(select(Event).where(Event.slug == event_slug))
    event = result.scalars().first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    room = await _verify_token_rbac(db, token, event, room_id, lock_event=True)
    target_room_id = _extract_room_id(room, room_id)

    # Collect statuses for all booths in the room
    result = await db.execute(select(DBBooth).where(DBBooth.room_id == target_room_id, DBBooth.event_id == event.id))
    booths_list = result.scalars().all()

    statuses = {}
    for b in booths_list:
        bid = make_booth_id(event_slug, target_room_id, b.language_code)
        statuses[b.language_code] = {
            "is_active": booths.get_booth_sync(bid) is not None,
            # Running transcription is tracked by the worker registry, not on the
            # in-memory Booth, which has no transcription_task attribute.
            "transcription_running": bid in active_workers,
        }

    return {"room_id": target_room_id, "statuses": statuses}


def _format_timestamp(dt: datetime) -> str:
    """Normalize naive datetimes to UTC before formatting as ISO 8601 string."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


class TranscriptExportItem(BaseModel):
    """Schema for an individual transcript segment or translation item."""

    id: int = Field(description="Segment or translation unique identifier")
    text: str = Field(description="Transcribed or translated text content")
    created_at: str = Field(description="ISO-8601 timestamp when speech occurred")


class TranscriptExportResponse(BaseModel):
    """Schema for exported transcript response envelope."""

    event_slug: str = Field(description="Slug of the event")
    room_id: int | str = Field(description="Room identifier")
    language_code: str = Field(description="Language code of source transcript")
    target_lang: str | None = Field(default=None, description="Target translation language code if requested")
    segments: list[TranscriptExportItem] = Field(description="Chronological transcript segments")
    has_more: bool = Field(default=False, description="True if more segments exist beyond the requested limit")
    next_cursor: str | None = Field(default=None, description="Continuation cursor for fetching subsequent segments")


def _cursor_id(value: str) -> int | None:
    """A cursor's row id, or None unless it is plain ASCII digits within a 32-bit SQL integer."""
    # 2**31 - 1 has 10 digits; checking the length first also keeps int() away from very long strings.
    if value.isascii() and value.isdigit() and len(value) <= 10:
        number = int(value)
        if 0 < number <= 2**31 - 1:
            return number
    return None


def _to_utc(dt: datetime | None) -> datetime | None:
    """Normalize a datetime to timezone-aware UTC.

    If naive, assume UTC. If aware with a non-UTC offset, convert to UTC.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_playback_time(seconds: float, sep: str = ".") -> str:
    """Format elapsed seconds as HH:MM:SS.mmm (or HH:MM:SS,mmm)."""
    total_ms = int(round(seconds * 1000))
    hours = total_ms // 3_600_000
    minutes = (total_ms % 3_600_000) // 60_000
    secs = (total_ms % 60_000) // 1000
    ms = total_ms % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{sep}{ms:03d}"


def _sanitize_vtt_text(text: str) -> str:
    """Sanitize cue text for WebVTT format by collapsing blank lines and escaping syntax markers."""
    if not text:
        return ""
    cleaned = re.sub(r"(\r?\n\s*){2,}", "\n", text.strip())
    # Escape ampersands and angle brackets for WebVTT
    cleaned = cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # Neutralize any remaining arrow markers
    cleaned = cleaned.replace("-->", "--&gt;")
    return cleaned


def _sanitize_srt_text(text: str) -> str:
    """Sanitize cue text for SubRip (SRT) format by collapsing blank lines."""
    if not text:
        return ""
    return re.sub(r"(\r?\n\s*){2,}", "\n", text.strip())


class _TimedText(Protocol):
    """The two fields a transcript row needs to become a subtitle cue."""

    created_at: datetime
    text: str


def _cue_times(items: list[_TimedText], number: int, origin_utc: datetime, sep: str) -> tuple[str, str]:
    """Return the formatted start and end of cue ``number`` (1-based).

    A cue ends when the next line starts, or after 5 s. Both ends are rounded to whole
    milliseconds first, and the end is kept at least 1 ms after the start: a gap under
    1 ms would otherwise round to ``start == end``, which strict subtitle players drop.
    """
    start_sec = max(0.0, (_to_utc(items[number - 1].created_at) - origin_utc).total_seconds())
    end_sec = start_sec + 5.0
    if number < len(items):
        next_start_sec = (_to_utc(items[number].created_at) - origin_utc).total_seconds()
        if next_start_sec > start_sec:
            end_sec = min(end_sec, next_start_sec)
    start_ms = round(start_sec * 1000)
    end_ms = max(round(end_sec * 1000), start_ms + 1)
    return _format_playback_time(start_ms / 1000, sep), _format_playback_time(end_ms / 1000, sep)


def _to_vtt(items: list[_TimedText], origin: datetime | None = None) -> str:
    """Serialize transcript items to WebVTT format using playback elapsed offsets."""
    if not items:
        return "WEBVTT\n\n"
    if origin is None:
        origin = items[0].created_at
    origin_utc = _to_utc(origin)
    lines = ["WEBVTT", ""]
    for i, item in enumerate(items, 1):
        start, end = _cue_times(items, i, origin_utc, sep=".")
        cue_text = _sanitize_vtt_text(item.text)
        lines.extend([str(i), f"{start} --> {end}", cue_text, ""])
    return "\n".join(lines)


def _to_srt(items: list[_TimedText], origin: datetime | None = None) -> str:
    """Serialize transcript items to SubRip (SRT) format using playback elapsed offsets."""
    if not items:
        return ""
    if origin is None:
        origin = items[0].created_at
    origin_utc = _to_utc(origin)
    lines: list[str] = []
    for i, item in enumerate(items, 1):
        start, end = _cue_times(items, i, origin_utc, sep=",")
        cue_text = _sanitize_srt_text(item.text)
        lines.extend([str(i), f"{start} --> {end}", cue_text, ""])
    return "\n".join(lines)


def _parse_accept_header(accept: str | None) -> list[str]:
    """Parse media ranges from an Accept header ordered by descending quality value (q).

    Media ranges with q=0 (or invalid non-positive quality values) are treated
    as unacceptable and excluded.
    """
    if not accept or not isinstance(accept, str):
        return []

    parsed: list[tuple[float, int, str]] = []
    for idx, part in enumerate(accept.split(",")):
        part = part.strip()
        if not part:
            continue
        segments = [s.strip() for s in part.split(";")]
        media_type = segments[0].lower()
        if not media_type:
            continue
        q_val = 1.0
        for param in segments[1:]:
            param_key, sep, param_val = param.partition("=")
            if sep and param_key.strip().lower() == "q":
                try:
                    q_val = float(param_val.strip())
                except ValueError:
                    q_val = 1.0
        if q_val > 0.0:
            parsed.append((q_val, -idx, media_type))

    parsed.sort(reverse=True)
    return [media_type for _, _, media_type in parsed]


@router.get(
    "/events/{event_slug}/rooms/{room_id}/booths/{language_code}/transcripts/export",
    response_model=TranscriptExportResponse,
    responses={
        200: {
            "description": "Exported transcript records in JSON, WebVTT, or SubRip format.",
            "content": {
                "application/json": {},
                "text/vtt": {"schema": {"type": "string"}},
                "text/plain": {"schema": {"type": "string"}},
                "text/srt": {"schema": {"type": "string"}},
                "application/x-subrip": {"schema": {"type": "string"}},
            },
        }
    },
    summary="Export transcripts",
)
async def export_transcript(
    event_slug: str,
    room_id: int | str,
    language_code: str,
    target_lang: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=20,
            description="Return translations in this language instead of source segments",
        ),
    ] = None,
    format: str | None = Query(
        None, pattern="^(json|vtt|srt)$", description="Export format: json (default), vtt, or srt"
    ),
    after: datetime | None = Query(None, description="Filter segments created after this UTC datetime"),
    before: datetime | None = Query(None, description="Filter segments created before this UTC datetime"),
    start_time: datetime | None = Query(None, description="Alias for after"),
    end_time: datetime | None = Query(None, description="Alias for before"),
    after_id: int | None = Query(
        None,
        ge=1,
        description="Optional segment ID tie-breaker for continuation when created_at matches after/start_time",
    ),
    cursor: str | None = Query(
        None, description="Opaque continuation cursor from the previous response (legacy timestamp/ID cursors accepted)"
    ),
    limit: int | None = Query(None, ge=1, description="Optional maximum number of segments to export (default: all)"),
    accept: str | None = Header(
        None, description="Content negotiation header (e.g. text/vtt, text/srt, application/x-subrip)"
    ),
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("transcripts:read")),
):
    """Export source transcript segments or translations for a room booth in chronological order.

    Supports JSON (default), WebVTT (text/vtt), and SubRip (text/plain, text/srt, application/x-subrip).
    By default, exports the complete transcript without truncation. Results can be filtered by time range
    (after/start_time, before/end_time) and optionally bounded by limit with cursor/after_id continuation.
    A limited export freezes its matching rows for one hour; pass next_cursor unchanged to read later pages.
    """
    target_lang = target_lang if isinstance(target_lang, str) else None

    new_snapshot_requested = isinstance(limit, int) and limit >= 1 and not (isinstance(cursor, str) and cursor.strip())
    event = await _get_event_for_request(db, event_slug, write_lock=False)
    if not event or getattr(event, "deleted_at", None) is not None:
        raise HTTPException(status_code=404, detail="Event not found")

    room = await _verify_token_rbac(db, token, event, room_id, lock_event=True)
    target_room_id = _extract_room_id(room, room_id)
    language_code = _validate_lang(language_code)

    # Validate that the booth exists within this event/room
    result = await db.execute(
        select(DBBooth).where(
            DBBooth.room_id == target_room_id,
            DBBooth.language_code == language_code,
            DBBooth.event_id == event.id,
        )
    )
    booth = result.scalars().first()
    # A removed booth's transcript is kept (#1364), so it can still be exported.
    if not booth:
        kept = await db.execute(
            select(TranscriptSegment.id)
            .where(TranscriptSegment.room_id == target_room_id, TranscriptSegment.language_code == language_code)
            .limit(1)
        )
        if language_code == "floor" or kept.scalars().first() is None:
            raise HTTPException(status_code=404, detail="Booth not found")

    raw_after = after if isinstance(after, datetime) else (start_time if isinstance(start_time, datetime) else None)
    raw_before = before if isinstance(before, datetime) else (end_time if isinstance(end_time, datetime) else None)
    parsed_after_id = after_id if isinstance(after_id, int) and after_id >= 1 else None
    parsed_limit = limit if isinstance(limit, int) and limit >= 1 else None
    cursor = cursor if isinstance(cursor, str) and cursor.strip() else None
    try:
        snapshot_cursor = parse_snapshot_cursor(cursor.strip()) if cursor else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid export cursor") from exc

    if cursor and snapshot_cursor is None:
        cursor_clean = cursor.strip()
        if "_" in cursor_clean:
            ts_part, _, id_part = cursor_clean.rpartition("_")
            try:
                cursor_after = datetime.fromisoformat(ts_part)
            except (ValueError, TypeError):
                cursor_after = None
            cursor_id = _cursor_id(id_part)
            # The cursor marks where the previous page ended, so paging continues from it even when
            # the client repeats after/start_time (#1451). A malformed cursor, or one from before the
            # window, is ignored; at the window's own start instant an explicit after_id remains
            # the tie-break, while a time-only filter stays exclusive.
            if cursor_after is not None and cursor_id is not None:
                if raw_after is None or _to_utc(cursor_after) > _to_utc(raw_after):
                    raw_after, parsed_after_id = cursor_after, cursor_id
                elif _to_utc(cursor_after) == _to_utc(raw_after) and parsed_after_id is not None:
                    parsed_after_id = max(cursor_id, parsed_after_id)
        elif (cursor_id := _cursor_id(cursor_clean)) is not None and raw_after is None and parsed_after_id is None:
            parsed_after_id = cursor_id

    after_dt = _to_utc(raw_after)
    before_dt = _to_utc(raw_before)
    snapshot_requested = new_snapshot_requested and raw_after is None and parsed_after_id is None
    snapshot_created = False

    conditions = [
        TranscriptSegment.room_id == target_room_id,
        TranscriptSegment.language_code == language_code,
    ]
    if after_dt and parsed_after_id is not None:
        conditions.append(
            or_(
                TranscriptSegment.created_at > after_dt,
                and_(
                    TranscriptSegment.created_at == after_dt,
                    TranscriptSegment.id > parsed_after_id,
                ),
            )
        )
    elif after_dt:
        conditions.append(TranscriptSegment.created_at > after_dt)
    elif parsed_after_id is not None:
        conditions.append(TranscriptSegment.id > parsed_after_id)

    if before_dt:
        conditions.append(TranscriptSegment.created_at < before_dt)

    if snapshot_cursor is not None:
        snapshot = await get_snapshot(db, snapshot_cursor)
        if snapshot is None or normalize_utc(snapshot.expires_at) <= utc_now():
            raise HTTPException(status_code=410, detail="Export cursor expired; start a new export")
        if (snapshot.event_id, snapshot.room_id, snapshot.language_code) != (event.id, target_room_id, language_code):
            raise HTTPException(status_code=404, detail="Export cursor not found")
        if target_lang is not None and target_lang != snapshot.target_lang:
            raise HTTPException(status_code=400, detail="Export target language differs from the first page")
        target_lang = snapshot.target_lang
        snapshot_rows, has_more = await read_snapshot_page(
            db, snapshot_cursor, parsed_limit, after_at=after_dt, before_at=before_dt, after_id=parsed_after_id
        )
        if not snapshot_rows:
            current_snapshot = await get_snapshot(db, snapshot_cursor)
            if current_snapshot is None or normalize_utc(current_snapshot.expires_at) <= utc_now():
                raise HTTPException(status_code=410, detail="Export cursor expired; start a new export")
        items = [SimpleNamespace(id=row.segment_id, text=row.text, created_at=row.created_at) for row in snapshot_rows]
        next_cursor = SnapshotCursor(snapshot.id, snapshot_rows[-1].position).encode() if has_more else None
    elif snapshot_requested:
        user_id = getattr(token, "user_id", None)
        if isinstance(user_id, int) and await export_snapshot_limiter.is_rate_limited(str(user_id)):
            raise HTTPException(status_code=429, detail="Too many new transcript exports; continue an existing export")
        event = await _lock_event_for_request(db, event, write_lock=True)
        if event is None or event.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Event not found")
        room_query = select(Room.id).where(Room.id == target_room_id, Room.event_id == event.id)
        if db.get_bind().dialect.name != "sqlite":
            room_query = room_query.with_for_update(read=True, key_share=True)
        if await db.scalar(room_query) is None:
            raise HTTPException(status_code=404, detail="Room not found")
        try:
            async with db.begin_nested():
                snapshot_id = await create_snapshot(
                    db,
                    event_id=event.id,
                    room_id=target_room_id,
                    language_code=language_code,
                    target_lang=target_lang,
                    conditions=conditions,
                )
                snapshot_rows, has_more = await read_snapshot_page(db, SnapshotCursor(snapshot_id, 0), parsed_limit)
        except SnapshotTooLargeError:
            snapshot_requested = False
        else:
            snapshot_created = True
            items = [SimpleNamespace(id=row.segment_id, text=row.text, created_at=row.created_at) for row in snapshot_rows]
            next_cursor = SnapshotCursor(snapshot_id, snapshot_rows[-1].position).encode() if has_more else None

    if snapshot_cursor is None and not snapshot_created and target_lang:
        stmt = (
            select(TranscriptSegment, TranscriptTranslation)
            .join(TranscriptSegment, TranscriptTranslation.segment_id == TranscriptSegment.id)
            .where(
                *conditions,
                TranscriptTranslation.language_code == target_lang,
            )
            .order_by(TranscriptSegment.created_at, TranscriptSegment.id)
        )
        if parsed_limit is not None:
            stmt = stmt.limit(parsed_limit + 1)

        result = await db.execute(stmt)
        all_rows = result.all()
        if parsed_limit is not None and len(all_rows) > parsed_limit:
            has_more = True
            rows = all_rows[:parsed_limit]
        else:
            has_more = False
            rows = all_rows

        items = [SimpleNamespace(id=seg.id, text=tr.text, created_at=seg.created_at) for seg, tr in rows]
    elif snapshot_cursor is None and not snapshot_created:
        stmt = select(TranscriptSegment).where(*conditions).order_by(TranscriptSegment.created_at, TranscriptSegment.id)
        if parsed_limit is not None:
            stmt = stmt.limit(parsed_limit + 1)

        result = await db.execute(stmt)
        all_rows = result.scalars().all()
        if parsed_limit is not None and len(all_rows) > parsed_limit:
            has_more = True
            items = all_rows[:parsed_limit]
        else:
            has_more = False
            items = all_rows

    if snapshot_cursor is None and not snapshot_created:
        if has_more and items:
            last_item = items[-1]
            next_cursor = f"{_to_utc(last_item.created_at).isoformat()}_{last_item.id}"
        else:
            next_cursor = None

    format_str = format if isinstance(format, str) else None
    accepted_types = _parse_accept_header(accept)

    srt_media_type = "text/plain"
    for media_type in accepted_types:
        if media_type in ("application/x-subrip", "text/srt", "text/plain"):
            srt_media_type = media_type
            break

    if format_str:
        resolved_format = format_str.lower()
    else:
        resolved_format = "json"
        for media_type in accepted_types:
            if media_type == "text/vtt":
                resolved_format = "vtt"
                break
            if media_type in ("application/x-subrip", "text/srt"):
                resolved_format = "srt"
                break
            if media_type == "application/json":
                resolved_format = "json"
                break

    headers: dict[str, str] = {}
    if has_more:
        headers["X-Has-More"] = "true"
    if next_cursor:
        headers["X-Next-Cursor"] = next_cursor

    if snapshot_created:
        # The request session commits only after the response is sent; a client may use the cursor before then.
        await db.commit()

    if resolved_format == "vtt":
        return PlainTextResponse(_to_vtt(items), media_type="text/vtt", headers=headers)
    if resolved_format == "srt":
        return PlainTextResponse(_to_srt(items), media_type=srt_media_type, headers=headers)

    return {
        "event_slug": event_slug,
        "room_id": target_room_id,
        "language_code": language_code,
        "target_lang": target_lang,
        "segments": [
            {
                "id": item.id,
                "text": item.text,
                "created_at": _format_timestamp(item.created_at),
            }
            for item in items
        ],
        "has_more": has_more,
        "next_cursor": next_cursor,
    }


@router.post("/events/{event_slug}/rooms/{room_id}/listener-token")
async def provision_listener_token(
    event_slug: str,
    room_id: int | str,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("listeners:provision")),
):
    event = await _get_event_for_request(db, event_slug, write_lock=True)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    await _verify_token_rbac(db, token, event, room_id, lock_event=True, write_lock=True)

    from portal.auth import create_listener_token

    t = create_listener_token(event_slug=event.slug)

    return {"listener_token": t}


class EventAPIKeysUpdate(BaseModel):
    openai_api_key: str | None = None
    deepgram_api_key: str | None = None
    nvidia_api_key: str | None = None
    elevenlabs_api_key: str | None = None
    translation_openai_api_key: str | None = None
    openrouter_api_key: str | None = None
    gemini_api_key: str | None = None
    anthropic_api_key: str | None = None
    groq_api_key: str | None = None
    atlascloud_api_key: str | None = None


@router.patch("/events/{event_slug}/api_keys", response_model=dict)
async def update_event_api_keys(
    event_slug: str,
    payload: EventAPIKeysUpdate,
    request: Request,
    token: OAuthToken = Depends(require_oauth_scope("events:write")),
    db: AsyncSession = Depends(get_db_session),
):
    from portal.crypto import encrypt_val

    event = await _get_event_for_request(db, event_slug, write_lock=True)

    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    await _verify_token_rbac(db, token, event, lock_event=True, write_lock=True)

    payload_data = payload.model_dump()
    for payload_field, event_attr in _API_KEY_FIELDS:
        value = payload_data[payload_field]
        if value is not None:
            setattr(event, event_attr, encrypt_val(value) if value else None)

    await db.commit()
    return {"status": "ok"}


class AttendanceVisitItem(BaseModel):
    id: str = Field(description="Unique visit UUID")
    room_id: int | None = Field(default=None, description="Room ID if assigned to a room")
    language_code: str = Field(description="Booth language code")
    display_name: str = Field(description="Interpreter display name")
    role: str = Field(description="Booth role")
    user_id: int | None = Field(default=None, description="Associated user ID if authenticated")
    invite_public_id: str | None = Field(default=None, description="Invite token public ID if joined via link")
    joined_at: str = Field(description="ISO 8601 UTC timestamp when interpreter joined")
    left_at: str | None = Field(default=None, description="ISO 8601 UTC timestamp when interpreter left, or None if live")
    is_active: bool = Field(description="True if interpreter is currently present in the booth")
    present_seconds: int = Field(description="Total seconds present in the booth")
    interpreting_seconds: int = Field(description="Total on-air interpreting seconds")


class AttendanceSummary(BaseModel):
    total_visits: int = Field(description="Total visits matching filters")
    unique_interpreters: int = Field(description="Count of distinct interpreters")
    total_present_seconds: int = Field(
        description="Total presence time in seconds across interpreters (overlapping visits per interpreter are counted once)"
    )
    total_interpreting_seconds: int = Field(
        description="Total on-air interpreting seconds across interpreters"
    )


class AttendancePagination(BaseModel):
    total: int = Field(description="Total visits matching filters")
    limit: int = Field(description="Applied pagination limit")
    offset: int = Field(description="Applied pagination offset")


class AttendanceFilters(BaseModel):
    day: str | None = Field(default=None, description="Applied day filter (YYYY-MM-DD)")
    tz: str = Field(description="Applied IANA timezone name")
    room_id: int | None = Field(default=None, description="Applied room filter")
    language_code: str | None = Field(default=None, description="Applied language code filter")


class EventAttendanceResponse(BaseModel):
    event_slug: str = Field(description="Event identifier")
    generated_at: str = Field(description="ISO 8601 UTC timestamp of report generation")
    filters: AttendanceFilters = Field(description="Applied query filters")
    summary: AttendanceSummary = Field(description="Aggregated attendance statistics")
    pagination: AttendancePagination = Field(description="Pagination details")
    visits: list[AttendanceVisitItem] = Field(description="List of visit records")


@router.get(
    "/events/{event_slug}/attendance",
    response_model=EventAttendanceResponse,
    responses={
        200: {
            "content": {
                "application/json": {},
                "text/csv": {
                    "schema": {"type": "string"},
                },
            },
            "description": "Attendance report in JSON or CSV format.",
        }
    },
)
async def get_event_attendance(
    event_slug: str,
    response: Response,
    day: Annotated[date | None, Query(description="Filter visits starting on this date (YYYY-MM-DD)")] = None,
    tz: Annotated[str | None, Query(max_length=64, description="IANA timezone name for day filtering (defaults to UTC)")] = None,
    room_id: Annotated[int | None, Query(description="Filter visits for this room")] = None,
    language_code: Annotated[str | None, Query(description="Filter visits for this language booth")] = None,
    format: Annotated[str, Query(pattern="^(json|csv)$", description="Response format: 'json' (default) or 'csv'")] = "json",
    limit: Annotated[int, Query(ge=1, le=500, description="Maximum number of visits to return in JSON format")] = 100,
    offset: Annotated[int, Query(ge=0, description="Pagination offset in JSON format")] = 0,
    db: AsyncSession = Depends(get_db_session),
    token: OAuthToken = Depends(require_oauth_scope("events:read")),
) -> EventAttendanceResponse | Response:
    """Retrieve interpreter attendance and working duration metrics for an event.

    Combines persisted attendance records from the database with live active visits
    from the in-memory attendance tracker. Supports filtering by date, room, and language,
    pagination, and CSV export.
    """
    if language_code:
        language_code = _validate_lang(language_code)

    event = await _get_event_for_request(db, event_slug, write_lock=False)
    if not event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

    await _verify_token_rbac(db, token, event, lock_event=True)

    target_tz: tzinfo = timezone.utc
    if tz:
        try:
            target_tz = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid IANA timezone: '{tz}'",
            )

    now = booths.attendance.clock()
    live_visits = booths.attendance.live_visits(event.slug)

    query = select(InterpreterAttendance).where(
        InterpreterAttendance.event_id == event.id,
        InterpreterAttendance.role == INTERPRETER,
    )
    if room_id is not None:
        query = query.where(InterpreterAttendance.room_id == room_id)
    if language_code:
        query = query.where(InterpreterAttendance.language_code == language_code)
    if day is not None:
        try:
            start_local = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=target_tz)
            end_local = start_local + timedelta(days=1)
            start_utc = start_local.astimezone(timezone.utc)
            end_utc = end_local.astimezone(timezone.utc)
        except OverflowError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Date '{day.isoformat()}' is out of range for timezone '{tz or 'UTC'}'",
            )
        query = query.where(
            InterpreterAttendance.joined_at >= start_utc,
            InterpreterAttendance.joined_at < end_utc,
        )
    query = query.order_by(InterpreterAttendance.joined_at.asc(), InterpreterAttendance.id.asc())

    result = await db.execute(query)
    db_rows = list(result.scalars())
    rows = rows_for_event(db_rows, live_visits, now)

    filtered_rows = [
        row
        for row in rows
        if row.role == INTERPRETER
        and (day is None or local_day(row.joined_at, target_tz) == day)
        and (room_id is None or row.room_id == room_id)
        and (language_code is None or row.language_code == language_code)
    ]

    user_ids = frozenset(r.user_id for r in filtered_rows if r.user_id is not None)
    users: dict[int, tuple[str, str]] = {}
    if user_ids:
        found = await db.execute(select(User.id, User.display_name, User.email).where(User.id.in_(user_ids)))
        users = {uid: (name or email, email) for uid, name, email in found.all()}
        for r in filtered_rows:
            if r.user_id is not None and r.user_id not in users:
                r.user_id = None

    public_ids = frozenset(r.invite_public_id for r in filtered_rows if r.invite_public_id)
    invite_labels: dict[str, str] = {}
    if public_ids:
        found = await db.execute(
            select(InviteToken.public_id, InviteToken.label).where(InviteToken.public_id.in_(public_ids))
        )
        invite_labels = {pid: label for pid, label in found.all() if label}

    people = summarize(filtered_rows, now, users=users, invite_labels=invite_labels)

    if format == "csv":
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(
            (
                "Interpreter",
                "Account or invite link",
                "Room ID",
                "Language",
                "Joined (UTC)",
                "Left (UTC)",
                "Minutes in booth",
                "Minutes interpreting",
            )
        )
        for person in people:
            for visit in sorted(person.visits, key=lambda v: (v.joined_at, v.room_id or 0, v.language_code)):
                writer.writerow(
                    (
                        csv_text(person.name),
                        csv_text(person.detail),
                        str(visit.room_id) if visit.room_id is not None else "",
                        visit.language_code,
                        f"{visit.joined_at.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S}",
                        f"{visit.left_at.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S}" if visit.left_at else "",
                        f"{visit.present_seconds / 60:.1f}",
                        f"{visit.interpreting_seconds / 60:.1f}",
                    )
                )
        suffix = f"-{day.isoformat()}" if day else ""
        filename = f"{event.slug}-attendance{suffix}.csv"
        return Response(
            content="\ufeff" + output.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    response.headers["Cache-Control"] = "no-store"

    summary = AttendanceSummary(
        total_visits=len(filtered_rows),
        unique_interpreters=len(people),
        total_present_seconds=sum(p.present_seconds for p in people),
        total_interpreting_seconds=sum(p.interpreting_seconds for p in people),
    )

    paginated_rows = filtered_rows[offset : offset + limit]
    visits: list[AttendanceVisitItem] = []
    for r in paginated_rows:
        end = r.left_at or now
        present = max(round((end - r.joined_at).total_seconds()), 0)
        interpreting = min(round(r.interpreting_seconds), present)
        visits.append(
            AttendanceVisitItem(
                id=r.id,
                room_id=r.room_id,
                language_code=r.language_code,
                display_name=r.display_name,
                role=r.role,
                user_id=r.user_id,
                invite_public_id=r.invite_public_id,
                joined_at=_format_timestamp(r.joined_at),
                left_at=_format_timestamp(r.left_at) if r.left_at else None,
                is_active=r.left_at is None,
                present_seconds=present,
                interpreting_seconds=interpreting,
            )
        )

    return EventAttendanceResponse(
        event_slug=event.slug,
        generated_at=_format_timestamp(now),
        filters=AttendanceFilters(
            day=day.isoformat() if day else None,
            tz=tz if tz else "UTC",
            room_id=room_id,
            language_code=language_code,
        ),
        summary=summary,
        pagination=AttendancePagination(
            total=len(filtered_rows),
            limit=limit,
            offset=offset,
        ),
        visits=visits,
    )
