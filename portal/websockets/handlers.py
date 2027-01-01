from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from jwt import InvalidTokenError
from sqlalchemy.exc import SQLAlchemyError

from portal.auth import (
    WSAuthError,
    booth_session_key,
    decode_token,
    is_invite_token_revoked,
    is_listener_token,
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
    persisted_session_is_valid,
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
    cutoff_epoch = manager.cutoff_revocation_epoch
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

    if user_id is not None:
        try:
            # Cleanup may finish while either the original read or a refresh is in flight.
            while manager.cutoff_revocation_epoch != cutoff_epoch:
                cutoff_epoch = manager.cutoff_revocation_epoch
                async with get_session() as db_session:
                    user = await get_user_by_id(db_session, user_id)
        except SQLAlchemyError:
            _log.exception("Failed to refresh WebSocket authorization after cutoff cleanup")
            await websocket.close(code=1011)
            return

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
            if not session.revoked:
                try:
                    valid_session = await persisted_session_is_valid(session)
                except SQLAlchemyError:
                    _log.exception("Failed to check persisted WebSocket authorization; closing for retry")
                    await websocket.close(code=1011)
                    break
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

            if not valid_session:
                access_ended = True
                await websocket.close(code=WS_CLOSE_REVOKED, reason=REASON_SESSION_EXPIRED)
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
        # Finish removal and the handoff broadcast even when the ASGI task is
        # cancelled on disconnect; other interpreters are still listening.
        with anyio.CancelScope(shield=True):
            await release_participant(session, immediate=access_ended or session.revoked)


@router.websocket("/ws/captions/{booth_id}")
async def ws_captions(websocket: WebSocket, booth_id: str) -> None:
    """WebSocket endpoint for live captions. Listener tokens are limited to their own event"""
    token = websocket.query_params.get("token", "")
    is_anonymous = not bool(token)
    account_user_id: int | None = None
    account_auth_payload: dict | None = None

    booth_event: str | None = None
    try:
        from portal.booth_identity import parse_booth_id

        booth_event, _, _ = parse_booth_id(booth_id)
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
                user = await resolve_session_user(payload)
                if user is None:
                    reject_code = 4001
                else:
                    account_user_id = user.id
                    account_auth_payload = payload
            elif is_listener_token(payload):
                if not payload.get("event_slug") or booth_event != payload["event_slug"]:
                    reject_code = 4003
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
                submitted = websocket.query_params.get("code") or websocket.cookies.get(
                    f"listener_code_{booth_event}"
                )
                user = (
                    await resolve_session_user(user_sess)
                    if user_sess and user_sess.get("user")
                    else None
                )
                invite_authorized = bool(invite_sess and await resolve_booth_role(invite_sess, booth_id))
                is_authorized = user is not None or invite_authorized
                if user is not None and not invite_authorized:
                    # Only treat a matching join code as independent authorization when it is not throttled.
                    join_code_ok = False
                    if submitted and join_codes_match(submitted, ev.listener_join_code):
                        try:
                            join_code_ok = verify_join_code(
                                websocket.client.host if websocket.client else "unknown",
                                submitted,
                                ev.listener_join_code,
                            )
                        except JoinCodeThrottled:
                            join_code_ok = False
                    if not join_code_ok:
                        account_user_id = user.id
                        account_auth_payload = user_sess
                reject_code = 4001
                if not is_authorized:
                    try:
                        is_authorized = verify_join_code(
                            websocket.client.host if websocket.client else "unknown", submitted, ev.listener_join_code
                        )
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

    listener_manager.add(
        websocket,
        booth_id,
        is_anonymous=is_anonymous,
        user_id=account_user_id,
        auth_payload=account_auth_payload,
    )

    try:
        # Tell a newly connected listener whether the booth is already live, so
        # it doesn't have to wait for the next state change to start playback.
        await listener_manager.send_booth_state(websocket, booth_id)
        while True:
            await websocket.receive_text()
            if account_user_id is not None:
                listener_session = listener_manager.get_session(websocket)
                if listener_session is None or listener_session.revoked:
                    await websocket.close(code=WS_CLOSE_REVOKED, reason=REASON_SESSION_EXPIRED)
                    break
                try:
                    if not await persisted_session_is_valid(listener_session):
                        listener_session.revoked = True
                        await websocket.close(code=WS_CLOSE_REVOKED, reason=REASON_SESSION_EXPIRED)
                        break
                except SQLAlchemyError:
                    _log.exception("Failed to check persisted caption authorization; closing for retry")
                    await websocket.close(code=1011)
                    break
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        listener_manager.remove(websocket, booth_id)


async def _authorize_tts(
    websocket: WebSocket, room_id: int, language_code: str, booth_id: str, *, recheck: bool = False
) -> tuple[int | None, dict | None]:
    """Authorize a TTS WebSocket subscription before accept.

    The subscription key is (room_id, target language, source booth_id).
    The target language may differ from the source booth language for
    translated audio, so only the room coordinate must match exactly.
    Credentials must still be scoped to the same event and room.
    """
    from urllib.parse import urlparse

    import jwt

    from portal.auth import WSAuthError, decode_token, get_booth_sessions, resolve_booth_role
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
        except jwt.InvalidTokenError:
            raise WSAuthError("Invalid token.")

        if payload.get("user"):
            user = await resolve_session_user(payload)
            if user is None:
                raise WSAuthError("User session has been revoked.")
            if user.is_admin:
                return (user.id, payload)

        token_event = payload.get("event_slug", "")
        if is_listener_token(payload):
            if not token_event or token_event != event_slug:
                raise WSAuthError("Listener token event_slug does not match.")
            return (None, None)

        token_lang = payload.get("language_code", "")
        token_room = payload.get("room_id")
        if token_event and token_lang:
            if payload.get("token_id") is not None and await is_invite_token_revoked(
                str(payload["token_id"]), ttl=0, raise_on_error=True
            ):
                raise WSAuthError("Invitation revoked.")
            if (
                token_event != event_slug
                or (token_room is not None and str(token_room) != str(actual_room))
                or (token_lang != actual_lang and token_lang != target_lang)
            ):
                raise WSAuthError("Participant token scope does not match.")
            return (None, None)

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

    # 2. JWT in cookie
    sessions = get_booth_sessions(websocket)
    for payload in sessions.values():
        if payload.get("user"):
            user_payload = {k: v for k, v in payload.items() if k != "role"}
            user_role = await resolve_booth_role(user_payload, booth_id)
            if not user_role and target_lang != actual_lang:
                target_booth_id = f"{event_slug}-{actual_room}-{target_lang}"
                user_role = await resolve_booth_role(user_payload, target_booth_id)
            if user_role:
                sub = user_payload.get("sub")
                uid = int(sub) if sub is not None and not isinstance(sub, bool) else None
                return (uid, user_payload)
            continue

        token_event = payload.get("event_slug", "")
        if is_listener_token(payload):
            if not token_event or token_event != event_slug:
                raise WSAuthError("Listener token event_slug does not match.")
            return (None, None)

        token_lang = payload.get("language_code", "")
        token_room = payload.get("room_id")
        if token_event and token_lang:
            if payload.get("token_id") is not None and await is_invite_token_revoked(
                str(payload["token_id"]), ttl=0, raise_on_error=True
            ):
                raise WSAuthError("Invitation revoked.")
            if (
                token_event != event_slug
                or (token_room is not None and str(token_room) != str(actual_room))
                or (token_lang != actual_lang and token_lang != target_lang)
            ):
                raise WSAuthError("Participant token scope does not match.")
            return (None, None)

        raise WSAuthError("Token scope is required.")

    # 3. Listener code cookie
    cookie_code = websocket.cookies.get(f"listener_code_{event_slug}")
    if cookie_code:
        async with get_session() as db_session:
            ev = await get_event_by_slug(db_session, event_slug)
            if not ev or not ev.listener_join_code:
                raise WSAuthError("Invalid listener join code.")
        if recheck:
            # The connection was accepted with this code, so a recheck only confirms it is still the
            # event's code. It is not a guess: other clients' bad guesses from the same IP must not close it.
            if not join_codes_match(cookie_code, ev.listener_join_code):
                raise WSAuthError("Invalid listener join code.")
            return (None, None)
        try:
            is_valid = verify_join_code(
                websocket.client.host if websocket.client else "unknown", cookie_code, ev.listener_join_code
            )
        except JoinCodeThrottled as exc:
            raise WSAuthError("Too many join attempts.") from exc
        if not is_valid:
            raise WSAuthError("Invalid listener join code.")
        return (None, None)

    raise WSAuthError("Unauthorized.")


@router.websocket("/ws/tts/{room_id}/{language_code}/{booth_id}")
async def ws_tts(websocket: WebSocket, room_id: int, language_code: str, booth_id: str) -> None:
    """TTS WebSocket endpoint with pre-accept authorization."""
    try:
        user_id, auth_payload = await _authorize_tts(websocket, room_id, language_code, booth_id)
    except WSAuthError as exc:
        # Accept before closing: a close before accept() becomes an HTTP 403 and
        # browsers only report 1006, so the listener could not tell a refusal
        # (stop) from a dropped connection (reconnect). Nothing is registered or sent.
        # A throttled join code clears on its own, so it gets 1008 (retry) as on /ws/captions.
        await websocket.accept()
        await websocket.close(code=1008 if isinstance(exc.__cause__, JoinCodeThrottled) else 4003)
        return
    except SQLAlchemyError:
        _log.exception("TTS authorization database lookup failed")
        await websocket.accept()
        await websocket.close(code=1011)
        return

    async def authorize() -> None:
        await _authorize_tts(websocket, room_id, language_code, booth_id, recheck=True)

    await websocket.accept()
    tts_manager.add(
        websocket,
        room_id,
        language_code,
        booth_id,
        authorize=authorize,
        user_id=user_id,
        auth_payload=auth_payload,
    )
    try:
        if user_id is not None:
            tts_session = tts_manager.get_user_session(websocket)
            if tts_session is not None:
                try:
                    if not await persisted_session_is_valid(tts_session):
                        await websocket.close(code=WS_CLOSE_REVOKED, reason=REASON_SESSION_EXPIRED)
                        return
                except SQLAlchemyError:
                    _log.exception("Failed to recheck TTS authorization after accept; closing for retry")
                    await websocket.close(code=1011)
                    return
        while True:
            await websocket.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        tts_manager.remove(websocket, room_id, language_code, booth_id)
