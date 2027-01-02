from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from jwt import InvalidTokenError
from sqlalchemy.exc import SQLAlchemyError

from portal.auth import (
    WSAuthError,
    booth_session_key,
    decode_token,
    is_invite_token_revoked,
    is_listener_token,
    load_membership_scope,
    resolve_booth_role,
    resolve_session_user,
    resolve_ws_auth,
    token_issued_at,
    user_session_is_valid,
)
from portal.database import get_booth_language_name, get_session, get_user_by_id
from portal.join_code_limit import JoinCodeThrottled, join_codes_match
from portal.websockets.manager import (
    REASON_ACCOUNT_DEACTIVATED,
    REASON_AUTH_REVOKED,
    REASON_INVITE_REVOKED,
    REASON_SESSION_EXPIRED,
    WS_CLOSE_REVOKED,
    Session,
    _handle_accept_handoff,
    _handle_cancel_handoff,
    _handle_chat,
    _handle_get_state,
    _handle_initiate_handoff,
    _handle_join,
    _handle_leave,
    _handle_request_publish_ticket,
    _handle_set_active,
    _handle_set_broadcast_unlocked,
    _handle_update_state,
    listener_manager,
    manager,
    release_participant,
    tts_manager,
    utc_now,
)

_log = logging.getLogger(__name__)
ROLE_RECHECK_INTERVAL = 5.0
_monotonic = time.monotonic
router = APIRouter()


async def _refuse(websocket: WebSocket, code: int, reason: str = "") -> None:
    """Refuse a booth socket with *code* in a way the browser can read.

    A close before ``accept()`` becomes an HTTP 403 handshake failure that
    browsers report as 1006, so clients would retry a session that can never
    succeed instead of telling the user why.
    """
    await websocket.accept()
    await websocket.close(code=code, reason=reason)


@router.websocket("/ws/booth/{booth_id}")
async def ws_booth(websocket: WebSocket, booth_id: str) -> None:
    """Handle WebSocket connections for booth coordination."""
    try:
        payload = await resolve_ws_auth(websocket, booth_id)
    except WSAuthError:
        return

    if is_listener_token(payload):
        await _refuse(websocket, 4003)
        return

    user_id: int | None = None
    if payload:
        sub = payload.get("sub")
        if sub is not None and not isinstance(sub, bool):
            try:
                user_id = int(sub)
            except (ValueError, TypeError):
                pass

    token_id: str | None = None
    if payload:
        tid = payload.get("token_id")
        if tid is not None and not isinstance(tid, bool):
            token_id = str(tid)

    revocation_epoch = (0, 0)
    user = None
    if user_id is not None:
        # Snapshot before the authorization read: a read that precedes the
        # Admin's commit can then never be paired with a post-commit snapshot.
        # Keyed by (user_wide, booth_specific) scope so revoking another booth
        # does not close this connection.
        revocation_epoch = manager.revocation_epoch(user_id, booth_id)
        async with get_session() as db_session:
            user = await get_user_by_id(db_session, user_id)
        if user is None or not user.is_active:
            await _refuse(websocket, WS_CLOSE_REVOKED, REASON_ACCOUNT_DEACTIVATED)
            return

    token_epoch = (0, 0)
    if token_id is not None:
        token_epoch = manager.token_revocation_epoch(token_id, booth_id)
        if await is_invite_token_revoked(token_id):
            await _refuse(websocket, WS_CLOSE_REVOKED, REASON_INVITE_REVOKED)
            return

    ws_granted_role = await resolve_booth_role(payload, booth_id)
    await websocket.accept()

    language_name = await get_booth_language_name(booth_id)

    issued_at = token_issued_at(payload)
    if user_id is not None and not user_session_is_valid(user, payload):
        await websocket.close(code=WS_CLOSE_REVOKED, reason=REASON_SESSION_EXPIRED)
        return

    session = Session(
        booth_id=booth_id,
        participant_id=None,
        language=language_name,
        channel_id=f"{booth_id}-audio",
        granted_role=ws_granted_role,
        auth_payload=payload,
        user_id=user_id,
        invite_token_id=token_id,
        session_key=booth_session_key(payload),
        issued_at=issued_at or (datetime.min.replace(tzinfo=timezone.utc) if user_id is not None else utc_now()),
    )
    if user_id is not None and manager.revocation_epoch(user_id, booth_id) != revocation_epoch:
        try:
            await websocket.close(code=WS_CLOSE_REVOKED, reason=REASON_AUTH_REVOKED)
        except (WebSocketDisconnect, RuntimeError, OSError):
            _log.debug("Revoked booth socket was already closing", exc_info=True)
        return

    if token_id is not None and manager.token_revocation_epoch(token_id, booth_id) != token_epoch:
        try:
            await websocket.close(code=WS_CLOSE_REVOKED, reason=REASON_INVITE_REVOKED)
        except (WebSocketDisconnect, RuntimeError, OSError):
            _log.debug("Revoked invite booth socket was already closing", exc_info=True)
        return

    if ws_granted_role is not None:
        manager.add(websocket, session)
    last_role_check = _monotonic()
    # Set when the server ends the session over access, so the participant does not wait to reconnect.
    access_ended = False

    try:
        while True:
            raw = await websocket.receive_text()
            if session.revoked:
                reason = REASON_INVITE_REVOKED if session.invite_token_id is not None else REASON_AUTH_REVOKED
                try:
                    await websocket.send_text(
                        json.dumps({"type": "booth:error", "message": "Session authorization has been revoked."})
                    )
                    await websocket.close(code=WS_CLOSE_REVOKED, reason=reason)
                except (WebSocketDisconnect, RuntimeError, OSError):
                    # close_user_sessions() may already have closed this socket.
                    _log.debug("Revoked booth socket was already closing", exc_info=True)
                access_ended = True
                break

            now = _monotonic()
            if now - last_role_check >= ROLE_RECHECK_INTERVAL:
                last_role_check = now

                try:
                    current_role = await resolve_booth_role(
                        session.auth_payload,
                        booth_id,
                    )
                except Exception:
                    _log.exception("Failed to recheck WebSocket booth role; keeping connection open")
                else:
                    if current_role != session.granted_role:
                        access_ended = True
                        await websocket.close(code=4003)
                        break
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_text(json.dumps({"type": "booth:error", "message": "Invalid JSON."}))
                continue

            if not isinstance(data, dict):
                await websocket.send_text(
                    json.dumps({"type": "booth:error", "message": "Message must be a JSON object."})
                )
                continue

            msg_type = data.get("type", "")
            if msg_type == "booth:join":
                await _handle_join(websocket, session, data)
            elif msg_type == "booth:leave":
                await _handle_leave(session)
            elif msg_type == "booth:chat":
                await _handle_chat(websocket, session, data)
            elif msg_type == "booth:set-active":
                await _handle_set_active(websocket, session, data)
            elif msg_type == "booth:get-state":
                await _handle_get_state(websocket, session, data)
            elif msg_type == "booth:update-state":
                await _handle_update_state(websocket, session, data)
            elif msg_type == "booth:request-publish-ticket":
                await _handle_request_publish_ticket(websocket, session, data)
            elif msg_type == "booth:set-broadcast-unlocked":
                await _handle_set_broadcast_unlocked(websocket, session, data)
            elif msg_type == "booth:initiate-handoff":
                await _handle_initiate_handoff(websocket, session, data)
            elif msg_type == "booth:accept-handoff":
                await _handle_accept_handoff(websocket, session, data)
            elif msg_type == "booth:cancel-handoff":
                await _handle_cancel_handoff(websocket, session, data)
            else:
                await websocket.send_text(
                    json.dumps({"type": "booth:error", "message": f"Unknown message type: {msg_type}"})
                )
    except WebSocketDisconnect:
        pass
    finally:
        manager.remove(websocket)
        await release_participant(session, immediate=access_ended or session.revoked)


async def _is_widget_token_active(room_id: int, token_wkh: str) -> bool:
    """Return True if *token_wkh* matches *room_id*'s current widget key fingerprint."""
    import hmac

    from portal.auth import hash_widget_key
    from portal.database import get_room_by_id, get_session

    async with get_session() as db_session:
        room = await get_room_by_id(db_session, room_id)
    if room is None or not room.widget_key:
        return False
    return hmac.compare_digest(hash_widget_key(room.widget_key), token_wkh)


@router.websocket("/ws/captions/{booth_id}")
async def ws_captions(websocket: WebSocket, booth_id: str) -> None:
    """WebSocket endpoint for live captions. Listener tokens are limited to their own event"""
    token = websocket.query_params.get("token", "")
    is_anonymous = not bool(token)
    widget_room_id: int | None = None
    widget_key_hash: str | None = None

    booth_event: str | None = None
    booth_room: int | None = None
    try:
        from portal.booth_identity import parse_booth_id

        booth_event, booth_room, _ = parse_booth_id(booth_id)
    except ValueError:
        if "/" in booth_id:
            booth_event = booth_id.split("/")[0]
        elif "-" in booth_id:
            booth_event = booth_id.rsplit("-", 1)[0]

    if token:
        reject_code: int | None = None
        try:
            payload = decode_token(token)
            if payload.get("user"):
                if await resolve_session_user(payload) is None:
                    reject_code = 4001
            elif is_listener_token(payload):
                token_room = payload.get("room_id")
                token_wkh = payload.get("wkh")
                if not payload.get("event_slug") or booth_event != payload["event_slug"]:
                    reject_code = 4003
                elif token_room is not None and (booth_room is None or str(token_room) != str(booth_room)):
                    reject_code = 4003
                elif token_wkh is not None:
                    if booth_room is None or not await _is_widget_token_active(booth_room, str(token_wkh)):
                        reject_code = 4003
                    else:
                        widget_room_id = booth_room
                        widget_key_hash = str(token_wkh)
            elif not payload.get("event_slug") or not await resolve_booth_role(payload, booth_id):
                reject_code = 4003
        except SQLAlchemyError:
            # A database outage is transient: 1011 lets the client retry instead of
            # treating the token as permanently rejected.
            _log.exception("Caption session lookup failed")
            reject_code = 1011
        except InvalidTokenError:
            reject_code = 4001
        if reject_code is not None:
            # Accept before closing: a close before accept() becomes an HTTP 403 and
            # browsers only report 1006, so clients could not tell a bad or expired
            # token (stop) from a dropped connection (reconnect).
            await websocket.accept()
            await websocket.close(code=reject_code)
            return
    else:
        if booth_event:
            from portal.auth import get_booth_sessions
            from portal.database import get_event_by_slug, get_session

            async with get_session() as db_session:
                ev = await get_event_by_slug(db_session, booth_event)

            if ev and ev.listener_join_code:
                from portal.join_code_limit import JoinCodeThrottled, verify_join_code

                sessions = get_booth_sessions(websocket)
                user_sess = sessions.get("user_token")
                invite_sess = sessions.get("session_token")
                is_authorized = bool(
                    user_sess and user_sess.get("user") and await resolve_session_user(user_sess) is not None
                )
                if not is_authorized and invite_sess:
                    is_authorized = bool(await resolve_booth_role(invite_sess, booth_id))
                reject_code = 4001
                if not is_authorized:
                    submitted = websocket.query_params.get("code") or websocket.cookies.get(f"listener_code_{booth_event}")
                    try:
                        is_authorized = verify_join_code(websocket.client.host if websocket.client else "unknown", submitted, ev.listener_join_code)
                    except JoinCodeThrottled:
                        reject_code = 1008
                if not is_authorized:
                    await websocket.accept()
                    await websocket.close(code=reject_code)
                    return
                is_anonymous = False

        if is_anonymous:
            from portal.config import settings

            max_anon = getattr(settings, "max_anonymous_caption_listeners_per_booth", 500)
            if not listener_manager.try_reserve_anonymous(websocket, booth_id, max_anon):
                await websocket.accept()
                await websocket.close(code=1008)
                return

    accepted = False
    try:
        await websocket.accept()
        accepted = True
    finally:
        if not accepted and is_anonymous:
            listener_manager.cancel_reservation(websocket, booth_id)

    listener_manager.add(websocket, booth_id, is_anonymous=is_anonymous, widget_room_id=widget_room_id)
    if widget_room_id is not None and widget_key_hash is not None:
        # Recheck after registering so a key rotated/disabled between connect auth
        # and registration cannot leave a revoked socket attached.
        try:
            still_active = await _is_widget_token_active(widget_room_id, widget_key_hash)
        except SQLAlchemyError:
            _log.exception("Widget caption recheck failed")
            listener_manager.remove(websocket, booth_id)
            await websocket.close(code=1011)
            return
        if not still_active:
            listener_manager.remove(websocket, booth_id)
            await websocket.close(code=4003)
            return

    try:
        # Tell a newly connected listener whether the booth is already live, so
        # it doesn't have to wait for the next state change to start playback.
        await listener_manager.send_booth_state(websocket, booth_id)
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        listener_manager.remove(websocket, booth_id)


async def _authorize_tts(
    websocket: WebSocket, room_id: int, language_code: str, booth_id: str, *, recheck: bool = False
) -> None:
    """Authorize a TTS WebSocket subscription at admission and during delivery.

    The subscription key is (room_id, target language, source booth_id).
    The target language may differ from the source booth language for
    translated audio, so only the room coordinate must match exactly.
    Credentials must still be scoped to the same event and room.
    """
    from urllib.parse import urlparse

    import jwt

    from portal.auth import EmbedTokenExpiredError, WSAuthError, decode_token, get_booth_sessions
    from portal.booth_identity import parse_booth_id, validate_language_code
    from portal.config import settings
    from portal.database import get_event_by_slug, get_session
    from portal.join_code_limit import JoinCodeThrottled, verify_join_code

    try:
        event_slug, actual_room, actual_lang = parse_booth_id(booth_id)
    except ValueError:
        raise WSAuthError("Invalid booth_id format.")

    if room_id != actual_room:
        raise WSAuthError("Mismatched room.")

    try:
        target_lang = validate_language_code(language_code)
    except ValueError:
        raise WSAuthError("Invalid language_code.")

    # 1. JWT in query param
    token = websocket.query_params.get("token", "")
    if token:
        try:
            payload = decode_token(token)
        except jwt.ExpiredSignatureError as exc:
            unverified = jwt.decode(
                token,
                settings.effective_jwt_secret,
                algorithms=["HS256"],
                options={"verify_exp": False},
            )
            if unverified.get("purpose") != "embed":
                raise WSAuthError("Token has expired.") from exc
            if not recheck:
                raise EmbedTokenExpiredError("Embed token has expired.") from exc
            payload = unverified
        except jwt.InvalidTokenError as exc:
            raise WSAuthError("Invalid token.") from exc

        if payload.get("user"):
            user = await resolve_session_user(payload)
            if user is None:
                raise WSAuthError("User session has been revoked.")
            if user.is_admin:
                return

        token_event = payload.get("event_slug", "")
        if is_listener_token(payload):
            if not token_event or token_event != event_slug:
                raise WSAuthError("Listener token event_slug does not match.")
            token_room = payload.get("room_id")
            if token_room is not None and str(token_room) != str(actual_room):
                raise WSAuthError("Listener token room_id does not match.")
            token_wkh = payload.get("wkh")
            if token_wkh is not None:
                if not await _is_widget_token_active(actual_room, str(token_wkh)):
                    raise WSAuthError("Widget key has been revoked.")
                websocket.state.widget_room_id = actual_room
            return

        token_lang = payload.get("language_code", "")
        token_room = payload.get("room_id")
        if token_event and token_lang:
            if payload.get("token_id") is not None and await is_invite_token_revoked(str(payload["token_id"]), ttl=0, raise_on_error=True):
                raise WSAuthError("Invitation revoked.")
            if (
                token_event != event_slug
                or (token_room is not None and str(token_room) != str(actual_room))
                or (token_lang != actual_lang and token_lang != target_lang)
            ):
                raise WSAuthError("Participant token scope does not match.")
            return

        raise WSAuthError("Token scope is required.")

    # For requests without a token that rely on cookies, check Origin strictly
    origin = websocket.headers.get("origin")
    if origin:
        parsed_origin = urlparse(origin)
        expected_pub = urlparse(settings.public_base_url)

        ws_scheme = websocket.url.scheme
        if ws_scheme == "ws":
            ws_scheme = "http"
        elif ws_scheme == "wss":
            ws_scheme = "https"

        allowed_origins = {
            (expected_pub.scheme, expected_pub.netloc),
            (ws_scheme, websocket.url.netloc),
        }
        if (parsed_origin.scheme, parsed_origin.netloc) not in allowed_origins:
            raise WSAuthError("Origin mismatch.")

    # 2. JWT in cookie. A session without access here is skipped, not refused: the same browser
    # may also hold the event's join code.
    ev = None
    event_checked = False
    for payload in get_booth_sessions(websocket).values():
        if payload.get("user"):
            user = await resolve_session_user(payload)
            if user is None:
                continue
            if user.is_admin:
                return
            # Any role in the event is enough to listen. A role looked up by booth would miss
            # the floor, which has no booth row.
            async with get_session() as db_session:
                if not event_checked:
                    ev = await get_event_by_slug(db_session, event_slug)
                    event_checked = True
                if ev is None:
                    continue
                scope = await load_membership_scope(db_session, user.id)
            event_ids = scope["owned_event_ids"] | scope["coordinated_event_ids"] | scope["interpreting_event_ids"]
            if ev.id in event_ids:
                return
            continue

        token_event = payload.get("event_slug", "")
        token_room = payload.get("room_id")
        if token_event != event_slug or (token_room is not None and str(token_room) != str(actual_room)):
            continue
        if is_listener_token(payload):
            return

        if payload.get("language_code", "") not in (actual_lang, target_lang):
            continue
        if payload.get("token_id") is not None and await is_invite_token_revoked(
            str(payload["token_id"]), ttl=0, raise_on_error=True
        ):
            continue
        return

    # 3. Listener code cookie
    cookie_code = websocket.cookies.get(f"listener_code_{event_slug}")
    if cookie_code:
        if not event_checked:
            async with get_session() as db_session:
                ev = await get_event_by_slug(db_session, event_slug)
        if not ev or not ev.listener_join_code:
            raise WSAuthError("Invalid listener join code.")
        # The handshake cookie is fixed, but we may first need it after a session or invite lapses.
        # Once verified, only check for rotation so other guesses from this IP cannot interrupt playback.
        if websocket.state.tts_code_verified:
            if not join_codes_match(cookie_code, ev.listener_join_code):
                raise WSAuthError("Invalid listener join code.")
            return
        try:
            is_valid = verify_join_code(
                websocket.client.host if websocket.client else "unknown", cookie_code, ev.listener_join_code
            )
        except JoinCodeThrottled as exc:
            raise WSAuthError("Too many join attempts.") from exc
        if not is_valid:
            raise WSAuthError("Invalid listener join code.")
        websocket.state.tts_code_verified = True
        return

    raise WSAuthError("Unauthorized.")


@router.websocket("/ws/tts/{room_id}/{language_code}/{booth_id}")
async def ws_tts(websocket: WebSocket, room_id: int, language_code: str, booth_id: str) -> None:
    """TTS WebSocket endpoint with pre-accept authorization."""
    websocket.state.tts_code_verified = False
    try:
        await _authorize_tts(websocket, room_id, language_code, booth_id)
    except WSAuthError as exc:
        # Accept before closing: a close before accept() becomes an HTTP 403 and
        # browsers only report 1006, so the listener could not tell a refusal
        # (stop) from a dropped connection (reconnect). Nothing is registered or sent.
        # Throttled join codes get 1008 (retry), expired embed tokens get 4001, and
        # other refusals get 4003.
        from portal.auth import EmbedTokenExpiredError

        await websocket.accept()
        if isinstance(exc.__cause__, JoinCodeThrottled):
            close_code = 1008
        elif isinstance(exc, EmbedTokenExpiredError):
            close_code = 4001
        else:
            close_code = 4003
        await websocket.close(code=close_code)
        return
    except SQLAlchemyError:
        _log.exception("TTS authorization database lookup failed")
        await websocket.accept()
        await websocket.close(code=1011)
        return

    async def authorize() -> None:
        await _authorize_tts(websocket, room_id, language_code, booth_id, recheck=True)

    await websocket.accept()
    widget_room_id = getattr(websocket.state, "widget_room_id", None)
    tts_manager.add(websocket, room_id, language_code, booth_id, authorize=authorize, widget_room_id=widget_room_id)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        tts_manager.remove(websocket, room_id, language_code, booth_id)
