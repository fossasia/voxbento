from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from portal.auth import get_current_user, load_membership_scope, require_user
from portal.config import settings
from portal.database import get_db_session
from portal.globals import asset_version_context
from portal.models import (
    Event,
    EventMembership,
    OAuthAuditLog,
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthConsentGrant,
    OAuthToken,
    User,
)
from portal.rate_limit import auth_rate_limiter, token_rate_limiter
from portal.roles import EVENT_OWNER, role_label
from portal.utils import safe_redirect

logger = logging.getLogger(__name__)
router = APIRouter(tags=["oauth"])

_BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(_BASE_DIR / "templates"), context_processors=[asset_version_context])

VALID_SCOPES = {
    "events:read": "Read event information",
    "events:write": "Manage events",
    "rooms:read": "Read room information",
    "rooms:write": "Manage rooms",
    "booths:read": "Read booth information",
    "booths:write": "Manage booths",
    "sessions:manage": "Start and stop transcription sessions",
    "sessions:read": "Read transcription session status",
    "transcripts:read": "Read and export transcripts",
    "listeners:provision": "Create listener access tokens",
    "webhooks:manage": "Manage webhook subscriptions",
}


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def is_absolute_http_url(uri: str) -> bool:
    """Whether ``uri`` is an absolute http(s) URL with a host.

    Clients registered before redirect URIs were validated can hold any string.
    Redirecting to one that is relative or uses another scheme (``javascript:``)
    would send the authorization response somewhere other than the client.
    """
    try:
        parts = urllib.parse.urlsplit(uri)
        # Reading .port is what raises ValueError for a malformed or out-of-range port.
        hostname, _port = parts.hostname, parts.port
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(hostname)


def verify_pkce(code_verifier: str, code_challenge: str, method: str) -> bool:
    if method == "S256":
        hashed = hashlib.sha256(code_verifier.encode()).digest()
        encoded = base64.urlsafe_b64encode(hashed).decode().rstrip("=")
        return encoded == code_challenge
    return False


def is_trusted_client(client: OAuthClient) -> bool:
    """Whether the operator trusts this client to check organizers itself (``OAUTH_TRUSTED_CLIENT_IDS``).

    Any approved developer can register a confidential client, so holding a secret is not enough
    to vouch for who organizes an event (#925).
    """
    return client.is_confidential and client.client_id in settings.oauth_trusted_client_id_set


# What a Room coordinator may let an app do: run live sessions and read, never manage rooms or
# booths (the roles table in website/docs/admin/members-and-roles.mdx).
COORDINATOR_SCOPES = frozenset(
    {
        "rooms:read",
        "booths:read",
        "sessions:manage",
        "sessions:read",
        "transcripts:read",
        "listeners:provision",
    }
)


async def _lock_oauth_event(db: AsyncSession, event_id: int) -> Event | None:
    """Serialize consent and token changes with event retirement."""
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE. Acquire the writer lock before reading the event.
        await db.execute(
            update(Event)
            .where(Event.id == event_id, Event.deleted_at.is_(None))
            .values(deleted_at=Event.deleted_at)
            .execution_options(synchronize_session=False)
        )
    return await db.get(Event, event_id, with_for_update=True, populate_existing=True)


async def get_effective_scopes(
    db: AsyncSession, user: dict, event_id: int | None, requested_scopes: list[str], client: OAuthClient
) -> list[str]:
    """The requested scopes this person may grant the app for this event.

    Event owners grant everything. Room coordinators, given per event, room or booth (#757),
    grant only COORDINATOR_SCOPES; the API still limits them to their rooms. Trusted
    clients check the organizer themselves.
    """
    scope = await load_membership_scope(db, int(user["sub"]))
    if event_id in scope["owned_event_ids"] or is_trusted_client(client):
        allowed = set(VALID_SCOPES)
    elif event_id in scope["coordinated_event_ids"]:
        allowed = set(COORDINATOR_SCOPES)
    else:
        allowed = set()
    return sorted(set(requested_scopes) & allowed & set(client.scopes_requested))


def _unavailable_event(request: Request, client: OAuthClient):
    headers = {"Cache-Control": "no-store"}
    if "text/html" not in request.headers.get("accept", ""):
        raise HTTPException(status_code=404, detail="Event not found.", headers=headers)
    return templates.TemplateResponse(
        request,
        "oauth/access_denied.html",
        {"app_name": client.name, "event_unavailable": True},
        status_code=404,
        headers=headers,
    )


@router.get("/oauth/authorize", include_in_schema=False)
async def authorize_get(
    request: Request,
    client_id: str,
    redirect_uri: str,
    response_type: str,
    scope: str = "",
    state: str = "",
    code_challenge: str = "",
    code_challenge_method: str = "",
    event: str = "",
    login_hint: str = "",
    require_all_scopes: bool = False,
    user: dict | None = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
):
    path_query = f"{request.url.path}?{request.url.query}" if request.url.query else request.url.path
    next_url = urllib.parse.quote(path_query)

    if user is None:
        login_url = f"/login?next={next_url}"
        if login_hint:
            login_url += f"&email={urllib.parse.quote(login_hint)}"
        return safe_redirect(url=login_url, status_code=status.HTTP_303_SEE_OTHER)

    if response_type != "code":
        raise HTTPException(status_code=400, detail="Unsupported response_type. Only 'code' is supported.")
    if code_challenge_method != "S256":
        raise HTTPException(status_code=400, detail="PKCE required. code_challenge_method must be 'S256'.")
    if not event:
        raise HTTPException(status_code=400, detail="Missing 'event' parameter.")

    client_ip = request.client.host if request.client else "unknown"
    if await auth_rate_limiter.is_rate_limited(f"auth_{client_ip}"):
        raise HTTPException(status_code=429, detail="Too many authorization requests.")

    # 1. Validate Client
    result = await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
    client = result.scalars().first()
    if not client or client.status != "active":
        raise HTTPException(status_code=400, detail="Invalid or inactive client_id.")

    if redirect_uri not in client.redirect_uris or not is_absolute_http_url(redirect_uri):
        raise HTTPException(status_code=400, detail="Invalid redirect_uri.")

    # 2. Validate Event
    evt_result = await db.execute(select(Event).where(Event.slug == event))
    evt = evt_result.scalars().first()
    # Check before creating a stub. A denied request must not reserve the slug.
    requested = scope.split()
    effective_scopes = await get_effective_scopes(db, user, evt.id if evt else None, requested, client)
    switch_url = f"/login?switch=1&next={next_url}" + (f"&email={urllib.parse.quote(login_hint)}" if login_hint else "")
    if not effective_scopes or (require_all_scopes and set(requested) != set(effective_scopes)):
        if "text/html" not in request.headers.get("accept", ""):
            raise HTTPException(
                status_code=403, detail="You do not have permission to grant the requested scopes for this event."
            )
        available = set(requested) & set(client.scopes_requested) & VALID_SCOPES.keys()
        app_can_connect = bool(available) and (not require_all_scopes or available == set(requested))
        return templates.TemplateResponse(
            request,
            "oauth/access_denied.html",
            {
                "app_name": client.name,
                # Only echo the requested slug, never reveal an inaccessible event's details.
                "slug": event,
                "email": user.get("email"),
                "owner_label": role_label(EVENT_OWNER),
                "switch_url": switch_url if app_can_connect else None,
            },
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    if not evt:
        # Auto-provision a stub event for OAuth flow
        from sqlalchemy.exc import IntegrityError

        try:
            async with db.begin_nested():
                evt = Event(slug=event, display_name=event)
                db.add(evt)
                await db.flush()
        except IntegrityError:
            evt_result = await db.execute(select(Event).where(Event.slug == event))
            evt = evt_result.scalars().first()
            if not evt:
                raise HTTPException(status_code=500, detail="Failed to create or fetch event.")

    if evt.deleted_at is not None:
        return _unavailable_event(request, client)

    return templates.TemplateResponse(
        request=request,
        name="oauth/consent.html",
        context={
            "client": client,
            "event": evt,
            "scopes": [(s, VALID_SCOPES.get(s, s)) for s in effective_scopes],
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": code_challenge_method,
            "scope_string": " ".join(effective_scopes),
            "current_user_email": user.get("email", ""),
            "switch_url": switch_url,
            "require_all_scopes": require_all_scopes,
        },
    )


@router.post("/oauth/authorize", include_in_schema=False)
async def authorize_post(
    request: Request,
    client_id: Annotated[str, Form()],
    redirect_uri: Annotated[str, Form()],
    state: Annotated[str, Form()],
    code_challenge: Annotated[str, Form()],
    code_challenge_method: Annotated[str, Form()],
    event_id: Annotated[int, Form()],
    scope: Annotated[str, Form()],
    action: Annotated[str, Form()],
    require_all_scopes: Annotated[bool, Form()] = False,
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    # Re-validate client and redirect URI before any redirect response
    result = await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
    client = result.scalars().first()
    if not client or client.status != "active" or redirect_uri not in client.redirect_uris:
        raise HTTPException(status_code=400, detail="Invalid client or redirect URI.")

    # Use the canonical registered redirect URI value for all redirects.
    validated_redirect_uri = next((uri for uri in client.redirect_uris if uri == redirect_uri), None)
    if not validated_redirect_uri or not is_absolute_http_url(validated_redirect_uri):
        raise HTTPException(status_code=400, detail="Invalid client or redirect URI.")

    if action == "deny":
        parsed_redirect = urllib.parse.urlparse(validated_redirect_uri)
        existing_query = urllib.parse.parse_qsl(parsed_redirect.query, keep_blank_values=True)
        existing_query.extend([("error", "access_denied"), ("state", state)])
        error_query = urllib.parse.urlencode(existing_query)
        error_url = urllib.parse.urlunparse(parsed_redirect._replace(query=error_query))
        return RedirectResponse(url=error_url, status_code=303)

    # The event may have been deleted while the consent page was open.
    event = await _lock_oauth_event(db, event_id)

    # Re-validate scopes live
    requested = scope.split()
    effective_scopes = await get_effective_scopes(db, user, event_id, requested, client=client)
    if require_all_scopes and set(requested) != set(effective_scopes):
        raise HTTPException(
            status_code=403,
            detail="Your permissions changed. Start the connection again with an account that owns this event.",
        )
    if not effective_scopes:
        raise HTTPException(status_code=403, detail="Forbidden")

    if event is None or event.deleted_at is not None:
        return _unavailable_event(request, client)

    # Save consent — handle race conditions with separate savepoints
    from sqlalchemy.exc import IntegrityError

    # 1. Manage consent grant in its own savepoint
    try:
        async with db.begin_nested():
            consent = OAuthConsentGrant(
                client_id=client.id, user_id=int(user["sub"]), event_id=event_id, scopes=effective_scopes
            )
            db.add(consent)
            await db.flush()
    except IntegrityError:
        # Consent grant already exists. Update the scopes.
        await db.execute(
            update(OAuthConsentGrant)
            .where(
                OAuthConsentGrant.client_id == client.id,
                OAuthConsentGrant.user_id == int(user["sub"]),
                OAuthConsentGrant.event_id == event_id,
            )
            .values(scopes=effective_scopes)
        )

    # No membership changes here. Clicking Allow proves only that someone is signed in; anyone can
    # open this page with any event. Event ownership is given at the token exchange, where a
    # trusted client proves itself with its secret (_handle_authorization_code_grant).

    # Generate authorization code
    code = generate_token()
    auth_code = OAuthAuthorizationCode(
        client_id=client.id,
        user_id=int(user["sub"]),
        event_id=event_id,
        scopes=effective_scopes,
        code_hash=hash_token(code),
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
        redirect_uri=redirect_uri,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db.add(auth_code)
    db.add(
        OAuthAuditLog(
            client_id=client.id, event_id=event_id, action="authorize", request_path="/oauth/authorize", status_code=303
        )
    )
    await db.flush()

    parsed_redirect = urllib.parse.urlparse(validated_redirect_uri)
    existing_query = urllib.parse.parse_qsl(parsed_redirect.query, keep_blank_values=True)
    existing_query.extend([("code", code), ("state", state)])
    redirect_query = urllib.parse.urlencode(existing_query)
    redirect_url = urllib.parse.urlunparse(parsed_redirect._replace(query=redirect_query))
    return RedirectResponse(url=redirect_url, status_code=303)


async def _handle_authorization_code_grant(
    db: AsyncSession,
    client: OAuthClient,
    code: str | None,
    redirect_uri: str | None,
    code_verifier: str | None,
    event: str | None = None,
) -> dict | JSONResponse:
    """Validate authorization code grant, verify PKCE, and issue access/refresh tokens."""
    if not code or not redirect_uri or not code_verifier:
        return JSONResponse(status_code=400, content={"error": "invalid_request"})

    code_hash = hash_token(code)

    # Fetch the details of the claimed code
    code_result = await db.execute(
        select(OAuthAuthorizationCode).where(OAuthAuthorizationCode.code_hash == code_hash)
    )
    auth_code = code_result.scalars().first()

    if not auth_code or auth_code.used or auth_code.is_expired:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})

    if auth_code.client_id != client.id or auth_code.redirect_uri != redirect_uri:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})

    if not verify_pkce(code_verifier, auth_code.code_challenge, auth_code.code_challenge_method):
        return JSONResponse(
            status_code=400, content={"error": "invalid_grant", "error_description": "PKCE verification failed"}
        )

    # The event on the code was chosen in the browser (#925). A client that sends the event it
    # started the flow for gets the code rejected when they differ, before any membership changes.
    # A trusted client makes the user an event owner below, so it must send that event.
    trusted = is_trusted_client(client)
    if trusted and not event:
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_request", "error_description": "Missing 'event' parameter"},
        )
    code_event = await db.get(Event, auth_code.event_id, with_for_update=True)
    if code_event is None or code_event.deleted_at is not None:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})
    if event is not None and event != code_event.slug:
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_grant", "error_description": "Code was issued for another event"},
        )

    # An Admin may deactivate the user between Allow and the exchange; they must not come out an owner.
    code_user = await db.get(User, auth_code.user_id)
    if code_user is None or not code_user.is_active:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})

    # Atomically claim the authorization code
    update_result = await db.execute(
        update(OAuthAuthorizationCode)
        .where(
            OAuthAuthorizationCode.code_hash == code_hash,
            OAuthAuthorizationCode.used.is_(False),
            # SQLite takes its writer lock at this statement, after the initial read.
            select(Event.id).where(Event.id == auth_code.event_id, Event.deleted_at.is_(None)).exists(),
        )
        .values(used=True)
        .execution_options(synchronize_session=False)
    )
    if update_result.rowcount == 0:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})

    # Issue tokens
    access_token_raw = generate_token()
    refresh_token_raw = generate_token()

    if trusted:
        from sqlalchemy.exc import IntegrityError

        try:
            async with db.begin_nested():
                membership_result = await db.execute(
                    select(EventMembership).where(
                        EventMembership.user_id == auth_code.user_id, EventMembership.event_id == auth_code.event_id
                    )
                )
                membership = membership_result.scalars().first()
                if membership:
                    if membership.role != EVENT_OWNER:
                        membership.role = EVENT_OWNER
                else:
                    membership = EventMembership(
                        user_id=auth_code.user_id, event_id=auth_code.event_id, role=EVENT_OWNER
                    )
                    db.add(membership)
                await db.flush()
        except IntegrityError:
            membership_result = await db.execute(
                select(EventMembership).where(
                    EventMembership.user_id == auth_code.user_id, EventMembership.event_id == auth_code.event_id
                )
            )
            membership = membership_result.scalars().first()
            if membership and membership.role != EVENT_OWNER:
                membership.role = EVENT_OWNER

    token_record = OAuthToken(
        client_id=client.id,
        user_id=auth_code.user_id,
        event_id=auth_code.event_id,
        scopes=auth_code.scopes,
        access_token_hash=hash_token(access_token_raw),
        refresh_token_hash=hash_token(refresh_token_raw),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db.add(token_record)
    await db.flush()  # materialise token_record.id before audit log
    db.add(
        OAuthAuditLog(
            token_id=token_record.id,
            client_id=client.id,
            event_id=auth_code.event_id,
            action="token_exchange_code",
            request_path="/oauth/token",
            status_code=200,
        )
    )
    await db.flush()

    return {
        "access_token": access_token_raw,
        "token_type": "Bearer",  # nosec B105 # OAuth authentication scheme, not a credential
        "expires_in": 3600,
        "refresh_token": refresh_token_raw,
        "scope": " ".join(auth_code.scopes),
        "event": code_event.slug,
    }


async def _handle_refresh_token_grant(
    db: AsyncSession,
    client: OAuthClient,
    refresh_token: str | None,
) -> dict | JSONResponse:
    if not refresh_token:
        return JSONResponse(status_code=400, content={"error": "invalid_request"})

    refresh_hash = hash_token(refresh_token)
    token_result = await db.execute(select(OAuthToken).where(OAuthToken.refresh_token_hash == refresh_hash))
    token_record = token_result.scalars().first()

    if not token_record or token_record.client_id != client.id:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})

    if token_record.revoked:
        # Refresh token reuse detected — revoke only this token's rotation family.
        # Walk up to the root of the chain via parent_token_id, then collect and
        # revoke every token that descends from that root. This leaves unrelated
        # sessions for the same client/user/event completely untouched.
        root_id = token_record.id
        current = token_record
        while current.parent_token_id is not None:
            parent = await db.get(OAuthToken, current.parent_token_id)
            if parent is None:
                break
            root_id = parent.id
            current = parent

        # Collect the entire family by following parent_token_id chains from root
        family_ids: list[int] = []
        to_visit = [root_id]
        while to_visit:
            current_id = to_visit.pop()
            family_ids.append(current_id)
            children_result = await db.execute(
                select(OAuthToken.id).where(OAuthToken.parent_token_id == current_id)
            )
            to_visit.extend(children_result.scalars().all())

        await db.execute(
            update(OAuthToken)
            .where(OAuthToken.id.in_(family_ids))
            .values(revoked=True)
        )
        db.add(
            OAuthAuditLog(
                client_id=client.id,
                event_id=token_record.event_id,
                action="token_reuse_detected",
                request_path="/oauth/token",
                status_code=400,
            )
        )
        await db.flush()
        return JSONResponse(
            status_code=400, content={"error": "invalid_grant", "error_description": "Token reuse detected"}
        )

    event = await _lock_oauth_event(db, token_record.event_id)
    if event is None or event.deleted_at is not None:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})

    # Another refresh can finish while we wait for the event lock. Only one request can rotate the pair.
    claimed = await db.execute(
        update(OAuthToken)
        .where(OAuthToken.id == token_record.id, OAuthToken.revoked.is_(False))
        .values(revoked=True)
    )
    if not claimed.rowcount:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})

    # Issue new token pair
    new_access_token_raw = generate_token()
    new_refresh_token_raw = generate_token()

    new_token_record = OAuthToken(
        client_id=client.id,
        user_id=token_record.user_id,
        event_id=token_record.event_id,
        scopes=token_record.scopes,  # Can be narrowed down, but keep same for now
        access_token_hash=hash_token(new_access_token_raw),
        refresh_token_hash=hash_token(new_refresh_token_raw),
        parent_token_id=token_record.id,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db.add(new_token_record)
    await db.flush()  # materialise new_token_record.id before audit log
    db.add(
        OAuthAuditLog(
            token_id=new_token_record.id,
            client_id=client.id,
            event_id=token_record.event_id,
            action="token_exchange_refresh",
            request_path="/oauth/token",
            status_code=200,
        )
    )
    await db.flush()

    return {
        "access_token": new_access_token_raw,
        "token_type": "Bearer",  # nosec B105 # OAuth authentication scheme, not a credential
        "expires_in": 3600,
        "refresh_token": new_refresh_token_raw,
        "scope": " ".join(token_record.scopes),
        "event": event.slug,
    }


@router.post("/oauth/token", response_class=JSONResponse)
async def token_exchange(
    request: Request,
    grant_type: Annotated[str, Form()],
    client_id: Annotated[str, Form()],
    client_secret: Annotated[str | None, Form()] = None,
    code: Annotated[str | None, Form()] = None,
    redirect_uri: Annotated[str | None, Form()] = None,
    code_verifier: Annotated[str | None, Form()] = None,
    refresh_token: Annotated[str | None, Form()] = None,
    event: Annotated[str | None, Form()] = None,
    db: AsyncSession = Depends(get_db_session),
):
    # Basic client validation
    result = await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
    client = result.scalars().first()
    if not client or client.status != "active":
        return JSONResponse(status_code=400, content={"error": "invalid_client"})

    if await token_rate_limiter.is_rate_limited(f"token_{client_id}"):
        return JSONResponse(status_code=429, content={"error": "slow_down", "error_description": "Rate limit exceeded"})

    if client.is_confidential:
        if not client_secret or client.client_secret_hash != hash_token(client_secret):
            return JSONResponse(status_code=401, content={"error": "invalid_client"})

    if grant_type == "authorization_code":
        return await _handle_authorization_code_grant(db, client, code, redirect_uri, code_verifier, event)

    elif grant_type == "refresh_token":
        return await _handle_refresh_token_grant(db, client, refresh_token)

    return JSONResponse(status_code=400, content={"error": "unsupported_grant_type"})


@router.post("/oauth/revoke")
async def revoke_token(
    token: Annotated[str, Form()],
    client_id: Annotated[str, Form()],
    client_secret: Annotated[str | None, Form()] = None,
    db: AsyncSession = Depends(get_db_session),
):
    result = await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
    client = result.scalars().first()
    if not client:
        return JSONResponse(status_code=400, content={"error": "invalid_client"})

    if client.is_confidential:
        if not client_secret or client.client_secret_hash != hash_token(client_secret):
            return JSONResponse(status_code=401, content={"error": "invalid_client"})

    t_hash = hash_token(token)

    # Try access token first
    token_result = await db.execute(select(OAuthToken).where(OAuthToken.access_token_hash == t_hash))
    token_record = token_result.scalars().first()

    if not token_record:
        # Try refresh token
        token_result = await db.execute(select(OAuthToken).where(OAuthToken.refresh_token_hash == t_hash))
        token_record = token_result.scalars().first()

    if token_record and token_record.client_id == client.id:
        token_record.revoked = True
        db.add(
            OAuthAuditLog(
                token_id=token_record.id,
                client_id=client.id,
                event_id=token_record.event_id,
                action="token_revoke",
                request_path="/oauth/revoke",
                status_code=200,
            )
        )
        await db.flush()

    return JSONResponse(status_code=200, content={})
