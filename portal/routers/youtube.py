"""Event-owner routes for "Sign in with YouTube" (#1087).

Read ``docs/youtube-connect.md`` first. The OAuth state (nonce, PKCE verifier, event,
room and user) travels in a short-lived signed cookie scoped to the callback path; the
callback re-checks the signed-in user and their ownership before storing anything.
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from portal import youtube_account as yt
from portal import youtube_caption_sync as caption_sync
from portal.auth import get_current_user, require_admin_csrf, require_event_owner, resolve_principal
from portal.config import settings
from portal.crypto import decrypt_val, encrypt_val
from portal.database import get_event_by_id, get_room_by_id, get_session
from portal.models import YouTubeConnection
from portal.program_ingest import room_lock
from portal.routers.program_ingest import _check_origin
from portal.utils import reject_unstorable_path_ids, safe_redirect

router = APIRouter(dependencies=[Depends(reject_unstorable_path_ids)])
logger = logging.getLogger(__name__)

EVENT_PATH = "/admin/events/{event_id}/youtube"
BROADCAST_PATH = "/admin/events/{event_id}/rooms/{room_id}/youtube/broadcast"
CAPTIONS_PATH = "/admin/events/{event_id}/rooms/{room_id}/youtube/captions"
CALLBACK_PATH = "/youtube/oauth/callback"
STATE_COOKIE = "vb_yt_oauth"
STATE_COOKIE_PATH = "/youtube/oauth"
STATE_MAX_AGE = 600
STATE_AUDIENCE = "voxbento:youtube-oauth"
NO_STORE = {"Cache-Control": "no-store"}


class BroadcastChoice(BaseModel):
    # A pasted watch/live/Studio link or a bare video id.
    broadcast: str = Field(min_length=1, max_length=300)


class CaptionChoice(BaseModel):
    # None or "" = off; "floor" = the spoken language; otherwise one of the room's translation languages.
    language: str | None = Field(default=None, max_length=20)


def _require_enabled() -> None:
    if not settings.youtube_connect_enabled:
        raise HTTPException(404, "Not Found")


def _room_page(event_id: int, room_id: int, outcome: str, owner: bool) -> str:
    # Event owners use the workspace namespace; an Admin without ownership stays in /admin.
    prefix = "/workspace" if owner else "/admin"
    return f"{prefix}/events/{event_id}/rooms/{room_id}/?youtube={outcome}#audio"


def _sign_in_again() -> JSONResponse:
    # A fixed message: exception text is never echoed back to the browser.
    return JSONResponse(
        {"detail": yt.REAUTH_MESSAGE, "last_error": yt.REAUTH_MESSAGE}, status_code=409, headers=NO_STORE
    )


def _finish(target: str) -> Response:
    response = safe_redirect(target)
    response.delete_cookie(
        STATE_COOKIE, path=STATE_COOKIE_PATH, secure=not settings.debug, httponly=True, samesite="lax"
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get(EVENT_PATH, dependencies=[Depends(require_event_owner)])
async def youtube_connection_status(event_id: int) -> JSONResponse:
    if not settings.youtube_connect_enabled:
        return JSONResponse({"available": False, "connected": False}, headers=NO_STORE)
    async with get_session() as session:
        if await get_event_by_id(session, event_id) is None:
            raise HTTPException(404, "Event not found")
        connection = await yt.get_connection(session, event_id)
    return JSONResponse(
        {
            "available": True,
            "connected": connection is not None,
            "channel_title": connection.channel_title if connection else None,
            "channel_id": connection.channel_id if connection else None,
            "connected_at": connection.connected_at.isoformat() if connection else None,
            "last_error": connection.last_error if connection else None,
        },
        headers=NO_STORE,
    )


@router.get(f"{EVENT_PATH}/connect", dependencies=[Depends(require_event_owner)])
async def youtube_connect(request: Request, event_id: int, room_id: int) -> Response:
    """Start the Google consent flow; Google sends the owner back to the callback."""
    _require_enabled()
    user = await get_current_user(request)
    if user is None:
        raise HTTPException(403, "Sign-in required.")
    async with get_session() as session:
        room = await get_room_by_id(session, room_id)
        if not room or room.event_id != event_id:
            raise HTTPException(404, "Room not found")
    nonce = secrets.token_urlsafe(32)
    verifier, challenge = yt.pkce_pair()
    state = jwt.encode(
        {
            "nonce": nonce,
            "verifier": verifier,
            "event_id": event_id,
            "room_id": room_id,
            "sub": str(user["sub"]),
            "aud": STATE_AUDIENCE,
            "exp": datetime.now(timezone.utc) + timedelta(seconds=STATE_MAX_AGE),
        },
        settings.effective_jwt_secret,
        algorithm="HS256",
    )
    response = RedirectResponse(yt.authorization_url(nonce, challenge), status_code=303)
    response.set_cookie(
        STATE_COOKIE,
        state,
        max_age=STATE_MAX_AGE,
        path=STATE_COOKIE_PATH,
        httponly=True,
        secure=not settings.debug,
        samesite="lax",
    )
    response.headers["Cache-Control"] = "no-store"
    logger.info("youtube event_id=%s room_id=%s action=connect_started", event_id, room_id)
    return response


@router.get(CALLBACK_PATH, include_in_schema=False)
async def youtube_oauth_callback(request: Request, state: str = "", code: str = "", error: str = "") -> Response:
    _require_enabled()
    try:
        claims = jwt.decode(
            request.cookies.get(STATE_COOKIE, ""),
            settings.effective_jwt_secret,
            algorithms=["HS256"],
            audience=STATE_AUDIENCE,
        )
        event_id, room_id, nonce = int(claims["event_id"]), int(claims["room_id"]), str(claims["nonce"])
        verifier, sub = str(claims["verifier"]), str(claims["sub"])
    except (jwt.InvalidTokenError, KeyError, TypeError, ValueError):
        raise HTTPException(400, "The YouTube sign-in expired. Start again from the room page.") from None
    if not state or not secrets.compare_digest(state.encode(), nonce.encode()):
        raise HTTPException(400, "The YouTube sign-in did not match. Start again from the room page.")
    user = await get_current_user(request)
    if user is None or str(user.get("sub")) != sub:
        raise HTTPException(403, "Sign in to VoxBento as the person who started the YouTube sign-in.")
    async with get_session() as session:
        principal = await resolve_principal(request, session)
    owner = event_id in principal["owned_event_ids"]
    if not (principal["is_admin"] or owner):
        raise HTTPException(403, "You don't have access to this event.")

    if error or not code:
        # The owner cancelled on Google's consent screen (error=access_denied) or Google sent nothing.
        return _finish(_room_page(event_id, room_id, "cancelled", owner))
    # Serialized with linking and disconnecting: a concurrent sign-in updates the row the first one
    # created, and no grant is obtained while another event's disconnect decides to revoke it.
    async with yt.event_lock(event_id), yt.connections_lock:
        return await _store_connection(event_id, room_id, owner, sub, code, verifier)


async def _store_connection(event_id: int, room_id: int, owner: bool, sub: str, code: str, verifier: str) -> Response:
    tokens = None
    try:
        tokens = await yt.exchange_code(code, verifier)
        channel = await yt.my_channel(tokens["access_token"])
    except (yt.YouTubeAuthError, yt.YouTubeAPIError) as exc:
        logger.warning("youtube event_id=%s action=connect_failed reason=%s", event_id, type(exc).__name__)
        # The grant exists at Google but will not be stored; give it back unless it may be in use.
        await _give_back(tokens["refresh_token"] if tokens else getattr(exc, "refresh_token", None))
        return _finish(_room_page(event_id, room_id, "error", owner))
    if channel is None:
        await yt.revoke(tokens["refresh_token"])
        return _finish(_room_page(event_id, room_id, "no-channel", owner))
    channel_id, channel_title = channel

    old_token = None
    try:
        async with get_session() as session:
            if await get_event_by_id(session, event_id) is None:
                raise HTTPException(404, "Event not found")
            connection = await yt.get_connection(session, event_id)
            channel_changed = connection is not None and connection.channel_id != channel_id
            if channel_changed and not await yt.channel_shared(session, connection):
                # Same channel: Google keeps one grant, so revoking the old token would revoke the new one.
                try:
                    old_token = decrypt_val(connection.refresh_token_enc)
                except ValueError:
                    old_token = None
            if channel_changed:
                # Rooms were linked to the old channel's broadcasts and stream keys.
                room_ids = await yt.clear_channel_links(session, event_id)
            else:
                room_ids = await yt.room_ids_for_event(session, event_id)
            if connection is None:
                connection = YouTubeConnection(event_id=event_id)
                session.add(connection)
            connection.channel_id = channel_id
            connection.channel_title = channel_title
            connection.refresh_token_enc = encrypt_val(tokens["refresh_token"])
            connection.scope = tokens["scope"][:500]
            connection.connected_by_user_id = int(sub)
            connection.last_error = None
            connection.connected_at = datetime.now(timezone.utc)
    except RuntimeError:
        # No API_KEY_ENCRYPTION_KEY: the token cannot be stored, so give it back unless it may be in use.
        await _give_back(tokens["refresh_token"], channel_id)
        logger.warning("youtube event_id=%s action=connect_failed reason=encryption_key", event_id)
        return _finish(_room_page(event_id, room_id, "error", owner))
    yt.forget_event(event_id, room_ids)
    if channel_changed:
        # Every room's broadcast (and caption choice) belonged to the old channel.
        for changed_room_id in room_ids:
            await caption_sync.stop(changed_room_id)
    await yt.revoke(old_token)
    logger.info("youtube event_id=%s action=connected", event_id)
    return _finish(_room_page(event_id, room_id, "connected", owner))


async def _give_back(refresh_token: str | None, channel_id: str | None = None) -> None:
    """Revoke a grant that was not stored, unless a stored connection may share it.

    Google keeps one grant per account and app: revoking a failed reconnect's token would also cut off the
    connection already stored for this or another event. Without a channel, any stored connection might share it.
    """
    if not refresh_token:
        return
    async with get_session() as session:
        if await yt.grant_may_be_stored(session, channel_id):
            return
    await yt.revoke(refresh_token)


@router.get(f"{EVENT_PATH}/broadcasts", dependencies=[Depends(require_event_owner)])
async def youtube_broadcasts(event_id: int) -> JSONResponse:
    _require_enabled()
    needs_sign_in = False
    async with get_session() as session:
        connection = await yt.get_connection(session, event_id)
        if connection is None:
            raise HTTPException(409, "Sign in with YouTube first.")
        try:
            broadcasts = await yt.list_broadcasts(connection)
        except yt.YouTubeAuthError:
            # access_token recorded last_error on the connection; committing shows it on the room page.
            needs_sign_in = True
        except yt.YouTubeAPIError as exc:
            raise HTTPException(502, yt.describe(exc)) from None
    if needs_sign_in:
        return _sign_in_again()
    return JSONResponse({"broadcasts": [b.summary() for b in broadcasts]}, headers=NO_STORE)


@router.put(BROADCAST_PATH, dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)])
async def youtube_broadcast_set(request: Request, event_id: int, room_id: int, choice: BroadcastChoice) -> JSONResponse:
    """Link the room to a broadcast; in relay mode this also fills in the relay destination."""
    _check_origin(request)
    _require_enabled()
    needs_sign_in = False
    restart_captions = False
    # The event lock keeps a disconnect or reconnect from landing between the YouTube lookups and
    # the commit, so a room can never keep a broadcast from a connection that is gone.
    async with room_lock(room_id), yt.event_lock(event_id):
        async with get_session() as session:
            room = await get_room_by_id(session, room_id)
            if not room or room.event_id != event_id:
                raise HTTPException(404, "Room not found")
            connection = await yt.get_connection(session, event_id)
            if connection is None:
                raise HTTPException(409, "Sign in with YouTube first.")
            previous = (room.youtube_broadcast_id, room.youtube_stream_id)
            try:
                broadcast = await yt.link_broadcast(session, room, connection, choice.broadcast)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            except RuntimeError:
                raise HTTPException(409, "The server encryption key is not configured; ask the operator.") from None
            except yt.YouTubeAuthError:
                # Nothing on the room changed; access_token recorded last_error for the commit.
                needs_sign_in = True
            except yt.YouTubeAPIError as exc:
                raise HTTPException(502, yt.describe(exc)) from None
            else:
                restart_captions = bool(room.youtube_captions_language) and previous != (
                    room.youtube_broadcast_id,
                    room.youtube_stream_id,
                )
                if restart_captions:
                    # Captions must never keep going to the previous broadcast's stream.
                    await caption_sync.stop(room_id)
                body = {
                    "broadcast_id": broadcast.id,
                    "title": broadcast.title,
                    "life_cycle_status": broadcast.life_cycle_status,
                    "stream_bound": bool(room.youtube_stream_id),
                    # Write-only like the manual form: whether a destination exists, never the key.
                    "destination_configured": bool(room.program_relay_server and room.program_relay_key_enc),
                }
    if needs_sign_in:
        return _sign_in_again()
    if restart_captions:
        caption_sync.kick(room_id)
    return JSONResponse(body, headers=NO_STORE)


@router.delete(BROADCAST_PATH, dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)])
async def youtube_broadcast_clear(request: Request, event_id: int, room_id: int) -> JSONResponse:
    """Unlink the broadcast. The relay destination stays until the owner removes it."""
    _check_origin(request)
    _require_enabled()
    async with room_lock(room_id):
        async with get_session() as session:
            room = await get_room_by_id(session, room_id)
            if not room or room.event_id != event_id:
                raise HTTPException(404, "Room not found")
            room.youtube_broadcast_id = None
            room.youtube_stream_id = None
            # Captions belonged to the broadcast; linking another one starts with captions off.
            room.youtube_captions_language = None
        await caption_sync.stop(room_id)
    yt.forget_room(room_id)
    logger.info("youtube event_id=%s room_id=%s action=broadcast_unlinked", event_id, room_id)
    return JSONResponse({"broadcast_id": None}, headers=NO_STORE)


@router.delete(EVENT_PATH, dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)])
async def youtube_disconnect(request: Request, event_id: int) -> JSONResponse:
    """Revoke VoxBento's access at Google and forget the channel for this event."""
    _check_origin(request)
    _require_enabled()
    token = None
    room_ids: list[int] = []
    # connections_lock: two events sharing a channel that disconnect together must not each
    # see the other and skip revoking the grant.
    async with yt.event_lock(event_id), yt.connections_lock:
        async with get_session() as session:
            connection = await yt.get_connection(session, event_id)
            if connection is not None:
                if not await yt.channel_shared(session, connection):
                    try:
                        token = decrypt_val(connection.refresh_token_enc)
                    except ValueError:
                        token = None
                room_ids = await yt.unlink_event_rooms(session, event_id)
                await session.delete(connection)
        yt.forget_event(event_id, room_ids)
        for unlinked_room_id in room_ids:
            await caption_sync.stop(unlinked_room_id)
        # Revoked before the lock is released, so no other event can obtain the grant in between.
        await yt.revoke(token)
    logger.info("youtube event_id=%s action=disconnected", event_id)
    return JSONResponse({"connected": False}, headers=NO_STORE)


@router.put(CAPTIONS_PATH, dependencies=[Depends(require_event_owner), Depends(require_admin_csrf)])
async def youtube_captions_set(request: Request, event_id: int, room_id: int, choice: CaptionChoice) -> JSONResponse:
    """Choose which captions go to the linked broadcast's CC track, or turn them off.

    Turning captions on sets the broadcast up for posted captions (before it goes live) and starts
    delivery at once; the choice is saved only when that worked, so a refusal changes nothing.
    """
    _check_origin(request)
    _require_enabled()
    language = (choice.language or "").strip() or None
    needs_sign_in = False
    async with room_lock(room_id), yt.event_lock(event_id):
        async with get_session() as session:
            room = await get_room_by_id(session, room_id)
            if not room or room.event_id != event_id:
                raise HTTPException(404, "Room not found")
            languages = await caption_sync.enabled_languages(session, room_id)
            if language is None:
                room.youtube_captions_language = None
                await caption_sync.stop(room_id)
                logger.info("youtube event_id=%s room_id=%s action=captions_off", event_id, room_id)
            else:
                connection = await yt.get_connection(session, event_id)
                if connection is None:
                    raise HTTPException(409, "Sign in with YouTube first.")
                if not room.youtube_broadcast_id or not room.youtube_stream_id:
                    raise HTTPException(409, "Choose this room's YouTube broadcast first.")
                problem = caption_sync.language_problem(room, language, languages)
                if problem:
                    raise HTTPException(422, problem)
                try:
                    await caption_sync.start(room, connection, language)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from None
                except yt.YouTubeAuthError:
                    # access_token recorded last_error on the connection; committing shows it on the room page.
                    needs_sign_in = True
                except yt.YouTubeAPIError as exc:
                    raise HTTPException(502, yt.describe(exc)) from None
                else:
                    room.youtube_captions_language = language
            body = caption_sync.status(room, languages)
    if needs_sign_in:
        return _sign_in_again()
    return JSONResponse(body, headers=NO_STORE)
