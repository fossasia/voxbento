from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from typing import NoReturn
from urllib.parse import urlparse

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, WebSocket, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from portal.booth_identity import parse_booth_id
from portal.config import settings
from portal.database import get_db_session
from portal.models import Room, User
from portal.roles import ADMIN, EVENT_OWNER, INTERPRETER, ROLE_RANK, ROOM_COORDINATOR, highest_role, is_at_least
from portal.security_headers import forwarded_https

logger = logging.getLogger(__name__)

security = HTTPBearer(auto_error=False)

_REVOKED_TOKEN_CACHE: dict[str, tuple[float, bool]] = {}


def invalidate_token_revocation_cache(token_str: str | None = None) -> None:
    """Invalidate the short-lived in-memory cache for revoked tokens."""
    if token_str is None:
        _REVOKED_TOKEN_CACHE.clear()
    else:
        _REVOKED_TOKEN_CACHE.pop(str(token_str), None)


async def is_invite_token_revoked(
    token_str: str, ttl: float = 5.0, *, raise_on_error: bool = False
) -> bool:
    """Check if an invite token is revoked in the database with a short TTL cache."""
    import asyncio
    import time
    now_mono = time.monotonic()
    key = str(token_str)
    cached = _REVOKED_TOKEN_CACHE.get(key)
    if cached is not None and (now_mono - cached[0] < ttl):
        return cached[1]

    from portal.database import get_invite_token_by_public_id, get_session
    for attempt in range(2):
        try:
            async with get_session() as session:
                tok = await get_invite_token_by_public_id(session, key)
                revoked = (tok is None) or (tok.revoked_at is not None)
                _REVOKED_TOKEN_CACHE[key] = (now_mono, revoked)
                return revoked
        except Exception:
            if attempt == 0:
                logger.warning(
                    "Transient error checking token revocation for public_id %s; retrying once", key
                )
                await asyncio.sleep(0.05)
                continue
            logger.exception(
                "Error checking token revocation for public_id %s after retry; failing closed", key
            )
            if raise_on_error:
                raise
            # Fail closed on database errors without poisoning the cache
            return True
    return True


# bcrypt only uses the first 72 bytes of a password, and bcrypt 5 raises
# ValueError for anything longer, so longer passwords are rejected up front.
PASSWORD_MAX_BYTES = 72
PASSWORD_TOO_LONG_MESSAGE = (
    f"Password must be at most {PASSWORD_MAX_BYTES} bytes. "
    "Accented letters and other non-ASCII characters count as more than one byte."
)


DISPLAY_NAME_MAX = 200
INVALID_DISPLAY_NAME = f"Enter a display name of up to {DISPLAY_NAME_MAX} characters, without control characters."


def clean_display_name(raw) -> str | None:
    """Collapse spaces and check the name. Returns None if it is empty, too long or has control characters."""
    if not isinstance(raw, str):
        return None
    # Check the raw value: split() would turn controls such as \t, \x1c or \x85 into spaces before a later check sees them.
    if any(unicodedata.category(ch) == "Cc" for ch in raw):
        return None
    name = " ".join(raw.split())
    if not name or len(name) > DISPLAY_NAME_MAX:
        return None
    return name


def display_name_left_blank(raw) -> bool:
    """True when an optional name field was left empty. Only plain spaces count as empty, so a
    value made of control characters (e.g. a lone tab) is still checked and refused."""
    return raw is None or (isinstance(raw, str) and not raw.strip(" "))


def password_too_long(password: str) -> bool:
    return len(password.encode()) > PASSWORD_MAX_BYTES


def hash_password(password: str) -> str:
    # Callers check password_too_long() first and show a form error; this guard keeps a
    # missed check from surfacing bcrypt's own ValueError.
    if password_too_long(password):
        raise ValueError(PASSWORD_TOO_LONG_MESSAGE)
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    if password_too_long(password):
        return False
    return bcrypt.checkpw(password.encode(), password_hash.encode())


def create_token() -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "iat": now,
        "exp": now + timedelta(seconds=settings.jwt_expiry_seconds),
        "purpose": "legacy_api",
    }
    return jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256")


def create_participant_token(
    *,
    booth_id: int,
    role: str,
    event_slug: str,
    room_id: int,
    language_code: str,
    token_id: str | int | None = None,
) -> str:
    """Create a JWT with role claims for a participant who joined via invite link."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(uuid.uuid4()),
        "jti": secrets.token_urlsafe(32),
        "booth_id": booth_id,
        "role": role,
        "event_slug": event_slug,
        "room_id": room_id,
        "language_code": language_code,
        "token_id": str(token_id) if token_id is not None else None,
        "iat": now,
        "exp": now + timedelta(seconds=settings.jwt_expiry_seconds),
    }
    return jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256")


# Listening is open to everyone with the event link or join code; it is not a
# role (#757). Listener tokens are marked with this "kind" instead.
LISTENER_TOKEN_KIND = "listener"  # nosec B105 # token kind discriminator, not a credential


def is_listener_token(payload: dict | None) -> bool:
    """True for listener and embed tokens, including ones issued before #757 (``role: "listener"``)."""
    if not isinstance(payload, dict):
        return False
    return payload.get("kind") == LISTENER_TOKEN_KIND or payload.get("role") == LISTENER_TOKEN_KIND


def create_listener_token(*, event_slug: str) -> str:
    """Create a short-lived JWT for listener access via API."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(uuid.uuid4()),
        "kind": LISTENER_TOKEN_KIND,
        "event_slug": event_slug,
        "iat": now,
        "exp": now + timedelta(seconds=settings.listener_token_expiry_seconds),
    }
    return jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256")


def hash_widget_key(widget_key: str) -> str:
    """Return a short SHA-256 fingerprint of a room widget key for JWT claims."""
    return hashlib.sha256(widget_key.encode("utf-8")).hexdigest()[:16]


def create_embed_token(
    *,
    event_slug: str,
    room_id: int | None = None,
    widget_key_hash: str | None = None,
) -> str:
    """Create a short-lived JWT for embed iframe access.

    Carries listener claims (kind='listener', event_slug, plus optional room_id)
    so it passes both the embed route's claim checks and /ws/captions or /ws/tts
    WebSocket authorization. When ``room_id`` is provided, /embed, /ws/captions,
    and /ws/tts enforce that the target channel belongs to that room.
    When ``widget_key_hash`` is provided, WebSocket endpoints also verify the
    room's current widget key fingerprint and revoke active sockets on rotation
    or disable.
    Uses a shorter expiry (embed_token_expiry_seconds, default 30 min) because
    the token is visible in the iframe src= attribute in the third party's HTML.
    """
    now = datetime.now(timezone.utc)
    payload: dict[str, object] = {
        "sub": str(uuid.uuid4()),
        "kind": LISTENER_TOKEN_KIND,
        "purpose": "embed",
        "event_slug": event_slug,
        "iat": now,
        "exp": now + timedelta(seconds=settings.embed_token_expiry_seconds),
    }
    if room_id is not None:
        payload["room_id"] = room_id
    if widget_key_hash is not None:
        payload["wkh"] = widget_key_hash
    return jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256")


def decode_token(token: str) -> dict:
    return jwt.decode(token, settings.effective_jwt_secret, algorithms=["HS256"])


class WSAuthError(Exception):
    """Raised when WebSocket authentication fails."""

    pass


class EmbedTokenExpiredError(WSAuthError):
    """Raised when a short-lived embed WebSocket token has expired."""

    pass


def token_issued_at(payload: dict) -> datetime | None:
    issued_at = payload.get("iat")
    if isinstance(issued_at, bool) or not isinstance(issued_at, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(issued_at, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def user_session_version(user: User) -> str:
    """Stable credential-snapshot version, including SQLite's naive UTC dates."""
    cutoff = user.sessions_valid_after
    if cutoff is None:
        return ""
    return cutoff.replace(tzinfo=timezone.utc).isoformat() if cutoff.tzinfo is None else cutoff.isoformat()


def user_session_is_valid(user: User | None, payload: dict) -> bool:
    """Honor account revocation for every consumer of a user session."""
    if user is None or not user.is_active:
        return False
    if "session_version" in payload and payload["session_version"] != user_session_version(user):
        return False
    cutoff = user.sessions_valid_after
    if cutoff is None:
        return True
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)
    issued_at = token_issued_at(payload)
    return issued_at is not None and issued_at > cutoff


async def resolve_session_user(payload: dict) -> User | None:
    """Resolve the live ``User`` row for a decoded ``user_token`` payload.

    Authorization must reflect current database state, not the claims frozen
    into a token at sign-in time. A ``user_token`` lives for
    ``jwt_expiry_seconds`` (24h by default), so trusting its ``is_admin`` claim
    on its own would let a demoted, deactivated, or deleted administrator keep
    full access until the token expires.

    Returns the ``User`` only when the row exists, is active, and the session
    was issued after any account revocation cutoff; otherwise ``None``.
    """
    sub = payload.get("sub")
    if not sub:
        return None
    try:
        user_id = int(sub)
    except (TypeError, ValueError):
        return None
    from portal.database import get_session, get_user_by_id

    async with get_session() as db_session:
        user = await get_user_by_id(db_session, user_id)
    return user if user_session_is_valid(user, payload) else None


async def load_membership_scope(db_session: AsyncSession, user_id: int) -> dict[str, set[int]]:
    """Load the events a user owns or interprets in and the events/rooms they coordinate."""
    from portal.database import (
        list_booth_memberships_for_user,
        list_memberships_for_user,
        list_room_memberships_for_user,
    )

    memberships = await list_memberships_for_user(db_session, user_id)
    rms = await list_room_memberships_for_user(db_session, user_id)
    bms = await list_booth_memberships_for_user(db_session, user_id)

    owned_event_ids = {m.event_id for m in memberships if m.role == EVENT_OWNER}
    # A Room coordinator can be given per event, room or booth (#757): an event-level
    # one coordinates every room of the event, a booth-level one that booth's room.
    whole_event_coordinator_ids = {m.event_id for m in memberships if m.role == ROOM_COORDINATOR}
    coordinated_rooms = {(rm.room_id, rm.room.event_id) for rm in rms if rm.role == ROOM_COORDINATOR and rm.room}
    coordinated_rooms |= {
        (bm.booth.room_id, bm.booth.event_id) for bm in bms if bm.role == ROOM_COORDINATOR and bm.booth
    }
    coordinated_room_ids = {room_id for room_id, _ in coordinated_rooms}
    coordinated_event_ids = {event_id for _, event_id in coordinated_rooms} | whole_event_coordinator_ids
    # Events where the person interprets (given for the whole event or a booth): they work from the booth lobby.
    interpreting_event_ids = {m.event_id for m in memberships if m.role == INTERPRETER}
    interpreting_event_ids |= {bm.booth.event_id for bm in bms if bm.role == INTERPRETER and bm.booth}

    return {
        "owned_event_ids": owned_event_ids,
        "coordinated_event_ids": coordinated_event_ids,
        "coordinated_room_ids": coordinated_room_ids,
        "whole_event_coordinator_ids": whole_event_coordinator_ids,
        "interpreting_event_ids": interpreting_event_ids,
    }


async def resolve_request_principal(request: Request, db_session: AsyncSession) -> dict:
    """Resolve and memoize the principal for the current request.

    Checks the user_token cookie, resolves the live User record, and loads
    the user's owned and coordinated events/rooms into memory once per request.
    """
    cached = getattr(request.state, "principal", None)
    if cached is not None:
        return cached

    user = None
    user_cookie = request.cookies.get("user_token", "")
    if user_cookie:
        try:
            payload = decode_token(user_cookie)
            if payload.get("user"):
                sub = payload.get("sub")
                if sub:
                    try:
                        uid = int(sub)
                        from portal.database import get_user_by_id

                        found = await get_user_by_id(db_session, uid)
                        if user_session_is_valid(found, payload):
                            user = found
                    except (ValueError, TypeError):
                        user = None
        except jwt.InvalidTokenError:
            user = None

    if user is None:
        principal = {
            "user": None,
            "user_id": None,
            "can_host": False,
            "is_admin": False,
            "owned_event_ids": set(),
            "coordinated_event_ids": set(),
            "coordinated_room_ids": set(),
            "whole_event_coordinator_ids": set(),
            "interpreting_event_ids": set(),
            "open_hosting_requests": 0,
            "pending_developer_accounts": 0,
            "has_developer_app": False,
        }
        request.state.principal = principal
        return principal

    from portal.database import (
        count_open_hosting_requests,
        count_pending_developer_accounts,
        has_approved_developer_app,
    )

    scope = await load_membership_scope(db_session, user.id)

    principal = {
        "user": user,
        "user_id": user.id,
        "can_host": bool(user.can_host),
        "hosting_revoked_at": getattr(user, "hosting_revoked_at", None),
        "is_admin": bool(user.is_admin),
        **scope,
        # Shown as the count on the Admin "Hosting access" menu item.
        "open_hosting_requests": await count_open_hosting_requests(db_session) if user.is_admin else 0,
        # Shown as the count on the Admin "Dev Accounts" menu item.
        "pending_developer_accounts": await count_pending_developer_accounts(db_session) if user.is_admin else 0,
        # Shows "Developer API" in the user menu.
        "has_developer_app": await has_approved_developer_app(db_session, user.id),
    }
    request.state.principal = principal
    request.state.user = user
    return principal


def coordinates_room(principal: dict, room_id: int, event_id: int | None) -> bool:
    """True if the person is a Room coordinator of this room (given per room, booth or whole event)."""
    return room_id in principal.get("coordinated_room_ids", set()) or (
        event_id is not None and event_id in principal.get("whole_event_coordinator_ids", set())
    )


async def resolve_principal(
    request: Request, db_session: AsyncSession, error_detail: str = "Sign-in required."
) -> dict:
    """Extract and verify user token to determine the principal.

    Always resolves the database record so that admin-flag revocations
    or deactivations take effect immediately without waiting for the JWT to expire.
    Raises HTTP 403 on failure.
    """
    principal = await resolve_request_principal(request, db_session)
    if principal["user"] is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=error_detail)
    return principal


async def require_room_event_access(
    room_id: int, request: Request, db_session: AsyncSession = Depends(get_db_session)
) -> None:
    """Admits Admins, owners of the room's event and coordinators of the room (e.g. floor transcription).

    Raises HTTP 403 (also for unknown rooms, to prevent room enumeration).
    """
    from portal.database import get_room_by_id

    principal = await resolve_principal(request, db_session)
    if principal["is_admin"]:
        return
    room = await get_room_by_id(db_session, room_id)
    if room is not None and (
        room.event_id in principal["owned_event_ids"] or coordinates_room(principal, room.id, room.event_id)
    ):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You don't have access to this room.")


async def require_owner_or_coordinator(request: Request) -> None:
    """Admits Admins, owners of the event and coordinators of the room in the path.

    Workspace requests use the event-owner policy. Legacy /admin/ paths keep
    letting room coordinators reach their rooms.
    Returns None on success; raises HTTP 403 on failure.
    """
    if getattr(request.state, "is_workspace", False):
        await require_event_owner(request)
        return

    event_id_str = request.path_params.get("event_id")
    event_id = int(event_id_str) if event_id_str and event_id_str.isdigit() else None
    room_id_str = request.path_params.get("room_id")
    room_id = int(room_id_str) if room_id_str and room_id_str.isdigit() else None

    from portal.database import get_session

    async with get_session() as db_session:
        principal = await resolve_principal(request, db_session)
        if principal["is_admin"]:
            return

        if room_id is not None:
            if coordinates_room(principal, room_id, event_id):
                return
            if event_id is not None:
                if event_id in principal["owned_event_ids"]:
                    return
            else:
                from portal.database import get_room_by_id

                room = await get_room_by_id(db_session, room_id)
                if room is not None and (
                    room.event_id in principal["owned_event_ids"] or coordinates_room(principal, room_id, room.event_id)
                ):
                    return
        elif event_id is not None:
            if event_id in principal["owned_event_ids"]:
                return
            if event_id in principal["coordinated_event_ids"]:
                return
        if event_id is None and room_id is None:
            if request.url.path.startswith("/admin/models/") or request.url.path.startswith("/workspace/models/"):
                if bool(principal["owned_event_ids"]):
                    return
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="You don't have access to this event."
                )
            if (
                principal.get("can_host")
                or bool(principal["owned_event_ids"])
                or bool(principal["coordinated_room_ids"])
            ):
                return
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You don't have access to this event.")


ADMIN_CSRF_COOKIE = "admin_csrf"


def generate_admin_csrf_token(session_id: str = "anonymous") -> str:
    """Generate a CSRF token bound to one authenticated session."""
    nonce = secrets.token_urlsafe(32)
    message = f"{session_id}.{nonce}".encode()
    signature = hmac.new(
        settings.effective_jwt_secret.encode(),
        message,
        hashlib.sha256,
    ).hexdigest()
    return f"{nonce}.{signature}"


def get_csrf_session_id(request: Request) -> str:
    """Return the ID of the current signed session, or the anonymous context."""
    for cookie_name in ("user_token", "session_token"):
        token = request.cookies.get(cookie_name, "")
        if not token:
            continue
        try:
            payload = decode_token(token)
        except jwt.InvalidTokenError:
            continue

        # Prefer a dedicated session ID. Do not bind a registered-user
        # session to its user ID, because multiple sessions can belong
        # to the same user.
        session_id = payload.get("jti")
        if session_id:
            return str(session_id)

    return "anonymous"


def is_valid_admin_csrf_token(token: str, session_id: str) -> bool:
    """Verify the token signature for the specified session."""
    try:
        nonce, signature = token.rsplit(".", 1)
    except ValueError:
        return False

    if not nonce or not signature:
        return False

    message = f"{session_id}.{nonce}".encode()
    expected = hmac.new(
        settings.effective_jwt_secret.encode(),
        message,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(signature, expected)


async def require_admin_csrf(request: Request) -> None:
    """Validate the CSRF double-submit token against the current session."""
    cookie_token = request.cookies.get(ADMIN_CSRF_COOKIE, "")
    submitted_token = request.headers.get("X-CSRF-Token", "")

    if not submitted_token:
        content_type = request.headers.get("content-type", "").lower()
        if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()
            submitted_token = str(form.get("csrf_token", ""))

    session_id = get_csrf_session_id(request)

    if (
        not cookie_token
        or not submitted_token
        or not secrets.compare_digest(cookie_token, submitted_token)
        or not is_valid_admin_csrf_token(cookie_token, session_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid CSRF token",
        )


async def require_admin(request: Request) -> None:
    """Admits Admins only (the platform-wide role)."""
    from portal.database import get_session

    async with get_session() as db_session:
        principal = await resolve_principal(request, db_session, error_detail="Admin access required.")
        if principal["is_admin"]:
            return
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required.")


async def require_event_owner(request: Request) -> None:
    """FastAPI dependency that guards event owner routes.

    Checks for a valid ``user_token`` whose owner currently has ``is_admin=True``,
    or an event_owner membership for the specified event, in the database.
    Routes without an ``event_id`` are general workspace entry points and accept
    a user who owns at least one event; event-scoped routes require ownership of
    that specific event.
    Returns None on success; raises HTTP 403 on failure.
    """
    event_id_str = request.path_params.get("event_id")
    event_id = int(event_id_str) if event_id_str and event_id_str.isdigit() else None
    room_id_str = request.path_params.get("room_id")
    room_id = int(room_id_str) if room_id_str and room_id_str.isdigit() else None

    from portal.database import get_session

    async with get_session() as db_session:
        principal = await resolve_principal(request, db_session)
        if principal["is_admin"]:
            return

        if event_id is not None:
            if event_id in principal["owned_event_ids"]:
                return
        elif room_id is not None:
            from portal.database import get_room_by_id

            room = await get_room_by_id(db_session, room_id)
            if room is not None and room.event_id in principal["owned_event_ids"]:
                return
        else:
            if request.url.path.startswith("/admin/models/") or request.url.path.startswith("/workspace/models/"):
                if bool(principal["owned_event_ids"]):
                    return
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="You don't have access to this event."
                )
            if principal.get("can_host") or bool(principal["owned_event_ids"]):
                return
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You don't have access to this event.")


async def require_hosting_access(request: Request) -> dict:
    """FastAPI dependency for event creation routes.

    Allows Admins and users with hosting access (can_host). Owning an event does
    not by itself allow creating more (#757, #761).
    Non-hosts receive a redirect to /account with an error message (or 403 on API).
    Unauthenticated users receive a redirect to /login?next=... (or 401 on API).
    """
    from portal.database import get_session
    from portal.exceptions import RedirectRequired

    async with get_session() as db_session:
        principal = await resolve_request_principal(request, db_session)
        if principal["user"] is None:
            if "application/json" in request.headers.get("accept", "") or request.url.path.startswith("/api/"):
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
            raise RedirectRequired(f"/login?next={request.url.path}")

        is_hosting_revoked = bool(principal.get("hosting_revoked_at") is not None)
        if principal["is_admin"]:
            return principal

        if is_hosting_revoked:
            if "application/json" in request.headers.get("accept", "") or request.url.path.startswith("/api/"):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Hosting access revoked.")
            raise RedirectRequired("/account?error=hosting_revoked")

        if principal["can_host"]:
            return principal

        if "application/json" in request.headers.get("accept", "") or request.url.path.startswith("/api/"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Hosting access required.")
        raise RedirectRequired("/account?error=hosting_access_required")


# Each template flag is "holds at least this role here", so the role order in
# portal/roles.py decides which flags a role implies.
_ACCESS_FLAG_ROLES = {
    "is_admin": ADMIN,
    "is_event_owner": EVENT_OWNER,
    "is_room_coordinator": ROOM_COORDINATOR,
}


def _role_in_scope(principal: dict, event_id: int | None, room: Room | None) -> str | None:
    """Highest management role the signed-in person holds for the page being rendered."""
    if principal["is_admin"]:
        return ADMIN
    owned = principal["owned_event_ids"]
    if room is not None:
        if room.event_id in owned:
            return EVENT_OWNER
        return ROOM_COORDINATOR if coordinates_room(principal, room.id, room.event_id) else None
    if event_id is not None:
        if event_id in owned:
            return EVENT_OWNER
        return ROOM_COORDINATOR if event_id in principal["coordinated_event_ids"] else None
    # No event or room in view (dashboard, account pages): any management access counts.
    if principal.get("can_host") or owned:
        return EVENT_OWNER
    return ROOM_COORDINATOR if principal["coordinated_event_ids"] else None


async def get_access_flags(request: Request, event_id: int | None = None, room_id: int | None = None) -> dict[str, bool]:
    """Which roles the signed-in person holds here, for templates (is_admin, is_event_owner, is_room_coordinator).

    Flags are derived from the user's current database state, so a demoted or
    deactivated administrator does not keep admin flags from a stale token.
    A room that does not exist, or does not belong to ``event_id``, gives no
    flags to anyone but an Admin.
    """
    from portal.database import get_room_by_id, get_session

    role: str | None = None
    async with get_session() as db_session:
        principal = await resolve_request_principal(request, db_session)
        if principal["user"] is not None:
            room = None
            scope_is_valid = True
            if room_id is not None and not principal["is_admin"]:
                room = await get_room_by_id(db_session, room_id)
                scope_is_valid = room is not None and (event_id is None or room.event_id == event_id)
            if scope_is_valid:
                role = _role_in_scope(principal, event_id, room)
    return {flag: is_at_least(role, required) for flag, required in _ACCESS_FLAG_ROLES.items()}


def is_cookie_secure(request: Request) -> bool:
    """Whether cookies set on this response should carry the ``Secure`` flag.

    True for direct or proxied HTTPS requests; otherwise only when the configured public URL
    is HTTPS outside debug mode, so plain-HTTP local development keeps working.
    """
    if request.url.scheme == "https" or forwarded_https(request.headers):
        return True
    return bool(settings.public_base_url.lower().startswith("https://") and not settings.debug)


def create_user_token(
    *,
    user_id: int,
    email: str,
    display_name: str = "",
    is_admin: bool = False,
    issued_at: datetime | None = None,
    session_version: str | None = None,
) -> str:
    """Create a JWT for a registered user session."""
    now = datetime.now(timezone.utc)
    # Datetime JWT claims lose fractional seconds, invalidating a fresh recovery
    # cookie when the cutoff was written earlier in the same second.
    payload = {
        "sub": str(user_id),
        "jti": secrets.token_urlsafe(32),
        "email": email,
        "display_name": display_name,
        "is_admin": is_admin,
        "user": True,
        "iat": (issued_at or now).timestamp(),
        "exp": now + timedelta(seconds=settings.jwt_expiry_seconds),
    }
    if session_version is not None:
        payload["session_version"] = session_version
    return jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256")


async def get_current_user(request: Request) -> dict | None:
    """Extract current user from user_token cookie. Returns None if not logged in."""
    cookie = request.cookies.get("user_token", "")
    if not cookie:
        return None
    try:
        payload = decode_token(cookie)
    except jwt.InvalidTokenError:
        return None
    if not payload.get("user"):
        return None
    if await resolve_session_user(payload) is None:
        return None
    return payload


async def get_accessible_event_ids(request: Request, *, user_id: int | None) -> tuple[bool, set[int] | None]:
    """Return (is_admin, allowed_event_ids) for the current request.

    Checks the user's active database record to determine Admin status.
    For non-Admins with a user_id, returns the set of event IDs the user
    may access (as event_owner or room_coordinator). Admins get None,
    meaning "all events".

    Args:
        request: The FastAPI Request (used to read cookies).
        user_id: The authenticated user's ID, or None for anonymous callers.

    Returns:
        (is_admin, allowed_event_ids) where allowed_event_ids is None for
        Admins (unrestricted) or a set[int] for regular users.
    """
    from portal.database import (
        get_session,
        get_user_by_id,
    )

    if user_id is None:
        # Anonymous/unauthenticated: no filter is applied (matches prior behaviour).
        return (False, None)

    async with get_session() as session:
        user = await get_user_by_id(session, user_id)
        if user is None or not user.is_active:
            # A missing or deactivated user gets no access at all, regardless of
            # the is_admin claim carried by their (possibly stale) token.
            return (False, set())
        if user.is_admin:
            return (True, None)
        scope = await load_membership_scope(session, user_id)
    return (False, scope["owned_event_ids"] | scope["coordinated_event_ids"])


async def require_user(request: Request) -> dict:
    """FastAPI dependency that requires a logged-in user.

    Returns the JWT payload dict with user_id, email, and is_admin.
    Raises HTTP 403 if not logged in.
    """
    user = await get_current_user(request)
    if user is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Login required.")
    return user


def get_booth_sessions(request: Request | WebSocket) -> dict[str, dict]:
    """Return decoded JWT payloads for all valid session cookies:
    'user_token' (registered user) and/or 'session_token' (invite link).
    """
    sessions: dict[str, dict] = {}
    for cookie_name in ("user_token", "session_token"):
        cookie = request.cookies.get(cookie_name, "")
        if not cookie:
            continue
        try:
            payload = decode_token(cookie)
            sessions[cookie_name] = payload
        except jwt.InvalidTokenError:
            continue
    return sessions


def booth_session_key(payload: dict | None) -> str | None:
    """Identify a booth session: a user account, or one invite-link visit.

    Every visit to an invite link gets its own ``sub``, so two people sharing a link stay apart.
    """
    if not isinstance(payload, dict) or not payload.get("sub") or is_listener_token(payload):
        return None
    if payload.get("user"):
        return f"user:{payload['sub']}"
    if payload.get("role"):
        return f"invite:{payload['sub']}"
    return None


def get_booth_session(request: Request | WebSocket) -> dict | None:
    """Return decoded JWT payload from either user_token (registered user) or session_token (invite link).

    Registered-user tokens (user_token) are checked FIRST so that a logged-in
    admin or event_admin is never shadowed by an older invite-link session_token
    cookie that may carry a lower role (for example an interpreter invite).

    Returns None if neither cookie exists or both are invalid.
    """
    for cookie_name in ("user_token", "session_token"):
        cookie = request.cookies.get(cookie_name, "")
        if not cookie:
            continue
        try:
            payload = decode_token(cookie)
            return payload
        except jwt.InvalidTokenError:
            continue
    return None


def _ws_scope_error(booth_id: str, payload: dict, credential: str) -> str | None:
    """Why *payload* may not be used on *booth_id*, or None when it may.

    A credential that names a role, an event, a language or a room has to be valid for
    the booth it is presented on, even when it names only some of them. One that names
    none of them, such as a signed-in account's cookie, carries no scope to check.
    """
    token_event = payload.get("event_slug", "")
    if is_listener_token(payload):
        # Event slugs may contain hyphens, so a prefix test would admit a token for
        # "conf" on the booth "conf-private-1-en". Compare the booth's own event.
        try:
            booth_event = parse_booth_id(booth_id)[0]
        except ValueError:
            booth_event = None
        if not token_event or booth_event != token_event:
            return f"Listener {credential} event_slug does not match booth_id."
        return None

    token_lang = payload.get("language_code", "")
    token_room = payload.get("room_id")
    if not (payload.get("role") or token_event or token_lang or token_room is not None):
        return None
    if not (token_event and token_lang):
        # Without both, the credential would be honoured on booths it was not issued for.
        return f"Participant {credential} is missing event or language scope."

    try:
        actual_event, actual_room, actual_lang = parse_booth_id(booth_id)
    except ValueError:
        return "Invalid booth_id format."

    if (
        token_event != actual_event
        or token_lang != actual_lang
        or (token_room is not None and str(token_room) != str(actual_room))
    ):
        return f"Participant {credential} scope does not match booth_id."
    return None


async def _ws_reject(websocket: WebSocket, code: int, message: str) -> NoReturn:
    """Close *websocket* with *code* and refuse the connection with *message*.

    Accept first: a close before ``accept()`` becomes an HTTP 403 handshake
    failure, which browsers report as 1006, so the client could not tell a
    refused session from a dropped connection and would keep retrying.
    """
    await websocket.accept()
    await websocket.close(code=code)
    raise WSAuthError(message)


async def _ws_token_payload(websocket: WebSocket, booth_id: str) -> dict | None:
    """Payload of a valid query token that settles the connection, else None.

    None means there is no token, or it carries no scope at all (the legacy access
    token), so the session cookies decide, as they always have.
    """
    token = websocket.query_params.get("token", "")
    if not token:
        return None
    try:
        payload = decode_token(token)
    except jwt.InvalidTokenError:
        await _ws_reject(websocket, 4001, "Invalid WebSocket token.")

    if payload.get("is_admin") or payload.get("admin"):
        return payload

    scope_error = _ws_scope_error(booth_id, payload, "token")
    if scope_error:
        await _ws_reject(websocket, 4003, scope_error)

    if (
        is_listener_token(payload)
        or payload.get("role")
        or (payload.get("event_slug") and payload.get("language_code"))
    ):
        return payload
    return None


async def _ws_cookie_payload(websocket: WebSocket, booth_id: str) -> dict:
    """The session cookie that speaks for the connection: an Admin, else the higher role."""
    sessions = get_booth_sessions(websocket)
    user_sess = sessions.get("user_token")
    invite_sess = sessions.get("session_token")
    if user_sess and invite_sess and user_sess.get("user") and await resolve_session_user(user_sess) is None:
        user_sess = None
    if user_sess and (user_sess.get("is_admin") or user_sess.get("admin")):
        return user_sess
    if user_sess and invite_sess:
        user_role = await resolve_booth_role(user_sess, booth_id)
        invite_role = await resolve_booth_role(invite_sess, booth_id)
        if ROLE_RANK.get(user_role or "", 0) >= ROLE_RANK.get(invite_role or "", 0):
            return user_sess
        return invite_sess
    return invite_sess or user_sess or {}


def _ws_origin_allowed(websocket: WebSocket) -> bool:
    """Whether the handshake's Origin, when it sends one, is this deployment's own host."""
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    expected_host = urlparse(settings.public_base_url).netloc
    actual_host = urlparse(origin).netloc or origin
    return actual_host in {expected_host, websocket.url.netloc}


async def resolve_ws_auth(websocket: WebSocket, booth_id: str) -> dict:
    """Resolves authentication for a WebSocket connection"""

    payload = await _ws_token_payload(websocket, booth_id)
    if payload is not None:
        return payload

    payload = await _ws_cookie_payload(websocket, booth_id)

    if not settings.booth_access_token:
        # Participant cookies for another booth stay connected without a role (#810). A
        # listener cookie is never a booth role, so one for another event is refused here
        # as it is on the token path, instead of being left to the booth handler.
        if is_listener_token(payload):
            scope_error = _ws_scope_error(booth_id, payload, "cookie")
            if scope_error:
                await _ws_reject(websocket, 4003, scope_error)
        return payload

    # Origin Check for Cookie fallback
    if not _ws_origin_allowed(websocket):
        await _ws_reject(websocket, 4003, "Origin mismatch.")

    # Cookie Fallback
    if not payload:
        await _ws_reject(websocket, 4001, "Missing WebSocket token and session cookie.")

    # Check Cookie Scope
    if payload.get("is_admin") or payload.get("admin"):
        return payload

    scope_error = _ws_scope_error(booth_id, payload, "cookie")
    if scope_error:
        await _ws_reject(websocket, 4003, scope_error)
    if is_listener_token(payload):
        return payload

    token_id = payload.get("token_id")
    if token_id is not None and await is_invite_token_revoked(str(token_id)):
        await _ws_reject(websocket, 4003, "Invitation revoked.")

    return payload


async def resolve_booth_role(
    sessions: list[dict] | dict | None,
    booth_id: str | None = None,
) -> str | None:
    """Extract the highest applicable role claim from session payloads.

    Accepts a list of session payloads (or a single session payload dict) and
    iterates over them to evaluate:
    - User account memberships in the database (BoothMembership, RoomMembership, EventMembership).
    - The Admin role, read from the database so a demoted Admin loses it at once.
    - Scoped invitation role claims.

    The highest privilege among all valid grants wins.
    """
    if not sessions:
        return None

    session_list: list[dict] = (
        [sessions] if isinstance(sessions, dict) else [s for s in sessions if isinstance(s, dict)]
    )
    if not session_list:
        return None

    roles: list[str] = []

    for sess in session_list:
        # 1. Admin: trust the account's current state, not the claim in the token.
        if sess.get("sub") and sess.get("user"):
            user = await resolve_session_user(sess)
            if user is None:
                continue
            if user.is_admin:
                return ADMIN
        elif sess.get("is_admin") or sess.get("admin"):
            roles.append(ADMIN)

        # 2. Direct role claim (e.g. invite token or mock payload)
        if "role" in sess:
            if sess.get("token_id") is not None and await is_invite_token_revoked(str(sess["token_id"])):
                continue
            role = sess["role"]
            scope_matches = True
            token_event = sess.get("event_slug")
            token_lang = sess.get("language_code")
            token_room = sess.get("room_id")
            if booth_id and not (token_event and token_lang):
                # A role claim without its event and language would apply to every booth.
                scope_matches = False
            elif booth_id:
                from portal.booth_identity import parse_booth_id

                try:
                    actual_event, actual_room, actual_lang = parse_booth_id(booth_id)
                    if token_event and token_event != actual_event:
                        scope_matches = False
                    if token_lang and token_lang != actual_lang:
                        scope_matches = False
                    if token_room is not None and str(token_room) != str(actual_room):
                        scope_matches = False
                except ValueError:
                    scope_matches = False
            if scope_matches:
                roles.append(role)

        # 3. Database memberships for registered user session
        if sess.get("sub") and booth_id:
            from sqlalchemy import select

            from portal.booth_identity import parse_booth_id
            from portal.database import (
                get_session,
                list_booth_memberships_for_user,
                list_memberships_for_user,
                list_room_memberships_for_user,
            )
            from portal.models import DBBooth, Event

            try:
                event_slug, room_id, lang_code = parse_booth_id(booth_id)
                uid_int = int(sess["sub"])
                async with get_session() as db_session:
                    stmt = (
                        select(DBBooth)
                        .join(Event)
                        .where(
                            Event.slug == event_slug,
                            Event.deleted_at.is_(None),
                            DBBooth.room_id == room_id,
                            DBBooth.language_code == lang_code,
                        )
                    )
                    booth = (await db_session.scalars(stmt)).first()
                    if booth:
                        bms = await list_booth_memberships_for_user(db_session, uid_int)
                        for bm in bms:
                            if bm.booth_id == booth.id:
                                roles.append(bm.role)
                                break
                        rms = await list_room_memberships_for_user(db_session, uid_int)
                        for rm in rms:
                            if rm.room_id == booth.room_id:
                                roles.append(rm.role)
                                break
                        memberships = await list_memberships_for_user(db_session, uid_int)
                        for m in memberships:
                            if m.event_id == booth.event_id:
                                roles.append(m.role)
                                break
            except ValueError:
                pass
            except Exception:
                logger.exception("Failed to resolve booth role from database")

    return highest_role(roles)


def can_perform_role(granted_role: str | None, requested_role: str) -> bool:
    """Return True if *granted_role* can do everything *requested_role* can.

    A coordinator can join as interpreter, but an interpreter cannot join as coordinator.
    """
    return is_at_least(granted_role, requested_role)


oauth2_bearer = HTTPBearer(auto_error=False)


def require_oauth_scope(*required_scopes: str):
    """Return a FastAPI dependency verifying the Bearer token has one of the required OAuth scopes."""

    async def dependency(
        request: Request,
        db: AsyncSession = Depends(get_db_session),
        token: HTTPAuthorizationCredentials | None = Depends(oauth2_bearer),
    ):
        """Verify Bearer token validity, client active status, expiration, and scope."""
        if not token:
            raise HTTPException(status_code=401, detail="Missing Bearer Token")

        from sqlalchemy import select
        from sqlalchemy.orm import joinedload

        from portal.models import OAuthToken

        token_hash = hashlib.sha256(token.credentials.encode()).hexdigest()
        result = await db.execute(
            select(OAuthToken).options(joinedload(OAuthToken.client)).where(OAuthToken.access_token_hash == token_hash)
        )
        oauth_token = result.scalars().first()

        if not oauth_token:
            raise HTTPException(status_code=401, detail="Invalid token")

        if oauth_token.revoked:
            raise HTTPException(status_code=401, detail="Token revoked")

        if not oauth_token.client or oauth_token.client.status != "active":
            raise HTTPException(status_code=401, detail="Client is not active")

        if oauth_token.is_expired:
            raise HTTPException(status_code=401, detail="Token expired")

        if not any(scope in oauth_token.scopes for scope in required_scopes):
            raise HTTPException(status_code=403, detail=f"Token missing required scope: {' or '.join(required_scopes)}")

        # Optional: Update last_used_at
        # oauth_token.last_used_at = datetime.now(timezone.utc)
        # await db.commit()

        return oauth_token

    return dependency
