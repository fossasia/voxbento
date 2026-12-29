from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

import jwt
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

from portal.auth import (
    create_listener_token,
    decode_token,
    get_current_user,
    is_cookie_secure,
    is_listener_token,
)
from portal.booth_identity import make_booth_id, make_mediamtx_path, validate_booth_language_code
from portal.config import settings
from portal.database import (
    get_event_by_slug,
    get_room_by_id,
    get_session,
    list_booths_for_event,
    list_booths_for_room,
    list_rooms_for_event,
)
from portal.globals import _JS_CACHE_BUST, asset_version_context
from portal.join_code_limit import JoinCodeThrottled, join_codes_match, verify_join_code
from portal.models import Event, Room
from portal.overlay_channels import overlay_channels
from portal.program_ingest import has_valid_credential
from portal.program_relay import RELAY_MODE, RTMPS_MODE
from portal.utils import _ensure_mediamtx_path

# Allowlists for embed theming params — no free-text values accepted.
_ALLOWED_THEMES = {"dark", "light"}
_ALLOWED_FONTS = {"inter", "roboto", "outfit"}
_PRIMARY_COLOR_RE = re.compile(r"^[0-9a-fA-F]{3,6}$")
_DEFAULT_PRIMARY = "2563eb"  # VoxBento primary blue (--vb-color-primary)

_BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(_BASE_DIR / "templates"), context_processors=[asset_version_context])

router = APIRouter()


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _submitted_code(request: Request, event_slug: str, code: str | None) -> str | None:
    """The join code this request submits, from the query parameter or the stored cookie."""
    return code or request.cookies.get(f"listener_code_{event_slug}")


def _set_listener_code_cookie(request: Request, response: Response, event_slug: str, code: str) -> None:
    response.set_cookie(
        f"listener_code_{event_slug}",
        code,
        httponly=True,
        secure=is_cookie_secure(request),
        samesite="lax",
        max_age=31536000,
    )


def has_floor_audio_source(room: Room) -> bool:
    """Offer configured floor audio independently of floor captions."""
    if room.floor_source != "program_ingest":
        return room.meeting_agent_enabled
    if not settings.program_ingest_enabled:
        return False
    if room.program_ingest_mode == RTMPS_MODE and not settings.rtmps_ingest_enabled:
        return False
    # Expired credentials and a disabled relay block new publishes. The reconciler keeps
    # the existing session until the sender leaves, unless ingest itself is switched off.
    if room.program_session_id:
        return True
    if room.program_ingest_mode == RELAY_MODE and not settings.program_relay_enabled:
        return False
    return has_valid_credential(room)


async def has_listener_access(
    request: Request, event_slug: str, listener_join_code: str | None, code: str | None
) -> bool:
    """Authenticate live accounts or a rate-limited event code before issuing access."""
    if await get_current_user(request) is not None:
        return True
    try:
        return verify_join_code(_client_ip(request), _submitted_code(request, event_slug, code), listener_join_code)
    except JoinCodeThrottled as exc:
        raise HTTPException(
            status_code=429,
            detail="Too many join attempts. Please try again later.",
            headers={"Retry-After": str(exc.retry_after), "Cache-Control": "no-store"},
        ) from exc


@router.get("/listener/{event_slug}")
async def listen_event_page(request: Request, event_slug: str, code: str | None = None) -> Any:
    """Listener page scoped by event, allowing users to select room and language."""
    async with get_session() as session:
        ev = await get_event_by_slug(session, event_slug)
        if not ev:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

        if not await has_listener_access(request, event_slug, ev.listener_join_code, code):
            return templates.TemplateResponse(
                request=request,
                name="listener_join.html",
                context={"event": ev, "error": "Invalid join code." if code else None},
            )

        rooms = await list_rooms_for_event(session, ev.id, limit=None)
        db_booths = await list_booths_for_event(session, ev.id, limit=None)

    booths_data = []
    ensure_tasks = []
    for b in db_booths:
        channel_id = b.mediamtx_path
        booth_lang_data = [
            {"code": lang.language_code, "name": lang.language_name} for lang in b.translation_languages if lang.enabled
        ]
        booths_data.append(
            {
                "id": b.id,
                "room_id": b.room_id,
                "language_code": b.language_code,
                "language_name": b.language_name,
                "channel_id": channel_id,
                "whep_url": f"{settings.mediamtx_whip_base}/{channel_id}/whep",
                "audio_delay_ms": b.room.audio_delay_ms,
                "translation_enabled": getattr(b, "translation_enabled", False),
                "translation_languages": booth_lang_data,
            }
        )
        ensure_tasks.append(_ensure_mediamtx_path(channel_id))

    rooms_data = []
    for r in rooms:
        lang_data = [
            {"code": lang.language_code, "name": lang.language_name, "tts_enabled": lang.tts_enabled}
            for lang in r.translation_languages
            if lang.enabled
        ]
        rooms_data.append(
            {
                "id": r.id,
                "audio_delay_ms": r.audio_delay_ms,
                "floor_translation_enabled": r.floor_translation_enabled,
                "floor_tts_enabled": r.floor_tts_enabled,
                "translation_languages": lang_data,
            }
        )

        # Caption-only rooms still need their floor channel even without a publisher.
        if r.floor_transcription_enabled or has_floor_audio_source(r):
            channel_id = make_mediamtx_path(ev.slug, r.id, "floor")
            # Floor translations and AI voice come from floor captions, so without them the entry is
            # plain audio and must not offer modes that can never produce output.
            captions_on = r.floor_transcription_enabled
            booths_data.append(
                {
                    "id": f"floor_{r.id}",
                    "room_id": r.id,
                    "language_code": "floor",
                    "language_name": "Floor Audio (Original)",
                    "channel_id": channel_id,
                    "whep_url": f"{settings.mediamtx_whip_base}/{channel_id}/whep",
                    "audio_delay_ms": r.audio_delay_ms,
                    "translation_enabled": captions_on and r.floor_translation_enabled,
                    "translation_languages": lang_data if captions_on else [],
                }
            )
            if r.floor_source != "program_ingest":
                ensure_tasks.append(_ensure_mediamtx_path(channel_id))

    if ensure_tasks:
        await asyncio.gather(*ensure_tasks)

    response = templates.TemplateResponse(
        request=request,
        name="listener-event.html",
        context={
            "event": ev,
            "rooms": rooms,
            "rooms_json": json.dumps(rooms_data),
            "booths_json": json.dumps(booths_data),
            "js_version": _JS_CACHE_BUST,
            # Same canonical-base-URL pattern as email.py / admin.py invite links, without the
            # join code so sharing the link doesn't hand out access to the event.
            "share_url": f"{settings.public_base_url}/listener/{ev.slug}",
        },
    )
    if code and join_codes_match(code, ev.listener_join_code):
        _set_listener_code_cookie(request, response, event_slug, ev.listener_join_code)
    return response


class RoomAudioDelay(TypedDict):
    audio_delay_ms: int


@router.get("/listener/{event_slug}/rooms/{room_id}/audio-delay", response_model=RoomAudioDelay)
async def listener_room_audio_delay(
    request: Request, event_slug: str, room_id: int, code: str | None = None
) -> RoomAudioDelay | JSONResponse:
    """Current audio delay for a room, polled by the listener page so organizer changes apply live."""
    async with get_session() as session:
        ev = await get_event_by_slug(session, event_slug)
        if not ev:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")
        if not await has_listener_access(request, event_slug, ev.listener_join_code, code):
            denied = JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": "Listener access required"})
            cookie_name = f"listener_code_{event_slug}"
            if not code and cookie_name in request.cookies:
                # Open tabs poll this every 3s, so a cookie left over from before the code was
                # regenerated would spend the venue's shared per-IP budget on every poll.
                denied.delete_cookie(cookie_name, httponly=True)
            return denied
        room = await get_room_by_id(session, room_id)
        if room is None or room.event_id != ev.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Room not found")
        return {"audio_delay_ms": room.audio_delay_ms}


@router.get("/overlay/{event_slug}/{room_id}/{language_code}/session")
@router.get("/overlay/{event_slug}/{room_id}/{language_code}")
async def subtitle_overlay(
    request: Request, event_slug: str, room_id: int, language_code: str, code: str | None = None
) -> Any:
    """Transparent caption layer for OBS / vMix browser sources, gated by the listener join code."""
    async with get_session() as session:
        ev = await get_event_by_slug(session, event_slug)
        if not ev:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")
        if not await has_listener_access(request, event_slug, ev.listener_join_code, code):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Listener access required")
        room = await get_room_by_id(session, room_id)
        if room is None or room.event_id != ev.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Room not found")
        channels = overlay_channels([room], await list_booths_for_room(session, room.id))
        channel = next((ch for ch in channels if ch.code == language_code.lower()), None)
        if channel is None:
            raise HTTPException(status_code=404, detail="Caption channel not found")
        booth_id = make_booth_id(ev.slug, room.id, channel.code)

    token = create_listener_token(event_slug=ev.slug)
    if request.url.path.endswith("/session"):
        response = JSONResponse(
            {"token": token, "booth_id": booth_id},
            headers={"Cache-Control": "no-store, private", "Referrer-Policy": "no-referrer"},
        )
        if code and join_codes_match(code, ev.listener_join_code):
            _set_listener_code_cookie(request, response, event_slug, ev.listener_join_code)
        return response
    response = templates.TemplateResponse(
        request=request,
        name="overlay.html",
        context={"event": ev, "booth_id": booth_id, "token": token, "language_code": channel.code},
        headers={
            "Cache-Control": "no-store, private",
            "Referrer-Policy": "no-referrer",
            # The workspace previews the overlay in an iframe; nothing else should frame it.
            "Content-Security-Policy": "frame-ancestors 'self'",
        },
    )
    if code and join_codes_match(code, ev.listener_join_code):
        _set_listener_code_cookie(request, response, event_slug, ev.listener_join_code)
    return response


def _verify_embed_token(token: str, event_slug: str) -> dict[str, Any]:
    """Validate the embed token and its listener/embed claims for ``event_slug``.

    Raises ``HTTPException(403)`` for a missing, expired, invalid, or mismatched token.
    """
    if not token:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing embed token.")

    try:
        payload = decode_token(token)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Embed token has expired.")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid embed token.")

    # Explicit claim checks — .get() only, never bare key access
    if not is_listener_token(payload):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Token is not a listener token.")
    if payload.get("purpose") != "embed":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Token must be an embed token.")
    if payload.get("event_slug") != event_slug:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Token is not valid for this event.")
    return payload


@dataclass(frozen=True)
class EmbedChannel:
    booth_id: str
    channel_id: str
    audio_mode: str = "whep"
    tts_booth_id: str = ""
    tts_language_code: str = ""


async def _resolve_embed_room(session: AsyncSession, ev: Event, room_id: int | None) -> tuple[Room, int]:
    """Resolve the target room and its audio delay for an embed request."""
    rooms = await list_rooms_for_event(session, ev.id, limit=None)
    if room_id is None:
        if not rooms:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No rooms found for this event.")
        if len(rooms) > 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This event has multiple rooms. Please use the /embed/{event_slug}/{room_id}/{language_code} URL instead.",
            )
        return rooms[0], rooms[0].audio_delay_ms

    room = next((r for r in rooms if r.id == room_id), None)
    if not room:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Room not found.")
    return room, room.audio_delay_ms


async def _resolve_embed_channel(
    session: AsyncSession, ev: Event, event_slug: str, room: Room, language_code: str
) -> EmbedChannel:
    """Resolve the booth id, mediamtx channel id, and audio mode for the requested language."""
    norm_lang = language_code.lower()
    try:
        booth_id = make_booth_id(ev.slug, room.id, norm_lang)
        channel_id = make_mediamtx_path(ev.slug, room.id, norm_lang)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid language code.")

    if norm_lang == "floor":
        return EmbedChannel(booth_id=booth_id, channel_id=channel_id, audio_mode="whep")

    db_booths = await list_booths_for_room(session, room.id)
    booth = next((b for b in db_booths if b.language_code.lower() == norm_lang), None)
    if booth is not None:
        return EmbedChannel(booth_id=booth_id, channel_id=channel_id, audio_mode="whep")

    if room.floor_translation_enabled:
        lang = next(
            (item for item in room.translation_languages if item.enabled and item.language_code.lower() == norm_lang),
            None,
        )
        if lang is not None:
            if room.floor_tts_enabled and lang.tts_enabled:
                floor_booth_id = make_booth_id(ev.slug, room.id, "floor")
                return EmbedChannel(
                    booth_id=booth_id,
                    channel_id="",
                    audio_mode="tts",
                    tts_booth_id=floor_booth_id,
                    tts_language_code=norm_lang,
                )
            return EmbedChannel(booth_id=booth_id, channel_id="", audio_mode="none")

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"No booth for language '{language_code}' in event '{event_slug}'.",
    )


def _sanitize_embed_theme(
    theme: str, font: str, primary_color: str, custom_css_url: str | None
) -> tuple[str, str, str, str | None]:
    """Sanitize embed theming params: theme, font, and color are allowlisted; custom CSS is accepted from arbitrary HTTPS URLs."""
    safe_theme = theme if theme in _ALLOWED_THEMES else "light"
    safe_font = font if font in _ALLOWED_FONTS else "inter"
    safe_primary = primary_color if _PRIMARY_COLOR_RE.match(primary_color) else _DEFAULT_PRIMARY

    safe_custom_css = None
    if custom_css_url and custom_css_url.startswith("https://"):
        safe_custom_css = custom_css_url

    return safe_theme, safe_font, safe_primary, safe_custom_css


def _build_embed_frame_policy() -> tuple[str, list[str], str]:
    """Build the frame-ancestors CSP value, allowed origins list, and postMessage target origin."""
    allowed_origins_list = [o.strip() for o in settings.embed_allowed_origins.split(",") if o.strip()]

    if allowed_origins_list:
        origins = " ".join(allowed_origins_list)
        frame_ancestors = f"frame-ancestors {origins}"
    else:
        frame_ancestors = "frame-ancestors *"

    if len(allowed_origins_list) == 1:
        postmessage_target_origin = allowed_origins_list[0]
    else:
        postmessage_target_origin = "*"

    return frame_ancestors, allowed_origins_list, postmessage_target_origin


def _build_embed_context(
    event_slug: str,
    language_code: str,
    whep_url: str,
    caption_url: str,
    token: str,
    safe_theme: str,
    safe_primary: str,
    safe_font: str,
    captions: bool,
    safe_custom_css: str | None,
    target_lang: str | None,
    headless: bool,
    postmessage_target_origin: str,
    allowed_origins_list: list[str],
    audio_delay_ms: int,
    audio_mode: str = "whep",
    tts_url: str = "",
) -> dict[str, Any]:
    """Assemble the Jinja2 context for the embed template."""
    return {
        "event_slug": event_slug,
        "language_code": language_code.strip().lower(),
        "whep_url": whep_url,
        "caption_url": caption_url,
        "tts_url": tts_url,
        "audio_mode": audio_mode,
        "token": token,
        "theme": safe_theme,
        "primary_color": safe_primary,
        "font_family": safe_font.capitalize(),
        "captions_enabled": captions,
        "custom_css_url": safe_custom_css,
        "target_lang_code": (
            target_lang.strip().lower() if target_lang and target_lang.strip() else language_code.strip().lower()
        ),
        "js_version": _JS_CACHE_BUST,
        "headless": headless,
        "postmessage_target_origin": postmessage_target_origin,
        "allowed_origins_list": allowed_origins_list,
        "audio_delay_ms": audio_delay_ms,
    }


async def _embed_listener_impl(
    request: Request,
    event_slug: str,
    language_code: str,
    room_id: int | None,
    token: str,
    theme: str,
    primary_color: str,
    font: str,
    captions: bool,
    custom_css_url: str | None,
    headless: bool,
    target_lang: str | None,
):
    # Authentication
    token_payload = _verify_embed_token(token, event_slug)

    # Resolve booth
    async with get_session() as session:
        ev = await get_event_by_slug(session, event_slug)
        if not ev:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found.")

        room, audio_delay_ms = await _resolve_embed_room(session, ev, room_id)
        token_room = token_payload.get("room_id")
        if token_room is not None and str(token_room) != str(room.id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Token is not valid for this room.")
        channel = await _resolve_embed_channel(session, ev, event_slug, room, language_code)

    clean_source_lang = language_code.strip().lower()
    clean_target_lang = target_lang.strip().lower() if target_lang and target_lang.strip() else None
    caption_booth_id = channel.booth_id
    if clean_target_lang and clean_target_lang != clean_source_lang:
        try:
            validated_target = validate_booth_language_code(clean_target_lang)
            caption_booth_id = make_booth_id(ev.slug, room.id, validated_target)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid target language code.")

    whep_url = f"{settings.mediamtx_whip_base}/{channel.channel_id}/whep" if channel.audio_mode == "whep" else ""
    host = settings.public_base_url.replace("https://", "").replace("http://", "")
    caption_url = f"wss://{host}/ws/captions/{caption_booth_id}"
    tts_url = (
        f"wss://{host}/ws/tts/{room.id}/{channel.tts_language_code}/{channel.tts_booth_id}"
        if channel.audio_mode == "tts"
        else ""
    )
    captions_effective = captions or channel.audio_mode == "none"

    # Sanitize theming params
    safe_theme, safe_font, safe_primary, safe_custom_css = _sanitize_embed_theme(
        theme, font, primary_color, custom_css_url
    )

    # Security headers
    frame_ancestors, allowed_origins_list, postmessage_target_origin = _build_embed_frame_policy()
    response_headers = {
        "Cache-Control": "no-store, private",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": frame_ancestors,
    }

    context = _build_embed_context(
        event_slug=event_slug,
        language_code=language_code,
        whep_url=whep_url,
        caption_url=caption_url,
        token=token,
        safe_theme=safe_theme,
        safe_primary=safe_primary,
        safe_font=safe_font,
        captions=captions_effective,
        safe_custom_css=safe_custom_css,
        target_lang=target_lang,
        headless=headless,
        postmessage_target_origin=postmessage_target_origin,
        allowed_origins_list=allowed_origins_list,
        audio_delay_ms=audio_delay_ms,
        audio_mode=channel.audio_mode,
        tts_url=tts_url,
    )

    return templates.TemplateResponse(request=request, name="embed.html", context=context, headers=response_headers)


@router.get("/embed/{event_slug}/{language_code}")
async def embed_listener_legacy(
    request: Request,
    event_slug: str,
    language_code: str,
    token: str = Query(""),
    theme: str = Query("light"),
    primary_color: str = Query(_DEFAULT_PRIMARY, alias="primaryColor"),
    font: str = Query("inter"),
    captions: bool = Query(False),
    custom_css_url: str | None = Query(None, alias="customCssUrl"),
    headless: bool = Query(False),
    target_lang: str | None = Query(None, alias="targetLang"),
):
    """Serve a standalone, iframe-safe listener embed."""
    return await _embed_listener_impl(
        request,
        event_slug,
        language_code,
        None,
        token,
        theme,
        primary_color,
        font,
        captions,
        custom_css_url,
        headless,
        target_lang,
    )


@router.get("/embed/{event_slug}/{room_id}/{language_code}")
async def embed_listener_scoped(
    request: Request,
    event_slug: str,
    room_id: int,
    language_code: str,
    token: str = Query(""),
    theme: str = Query("light"),
    primary_color: str = Query(_DEFAULT_PRIMARY, alias="primaryColor"),
    font: str = Query("inter"),
    captions: bool = Query(False),
    custom_css_url: str | None = Query(None, alias="customCssUrl"),
    headless: bool = Query(False),
    target_lang: str | None = Query(None, alias="targetLang"),
):
    """Serve a standalone, iframe-safe listener embed (scoped to a room)."""
    return await _embed_listener_impl(
        request,
        event_slug,
        language_code,
        room_id,
        token,
        theme,
        primary_color,
        font,
        captions,
        custom_css_url,
        headless,
        target_lang,
    )
