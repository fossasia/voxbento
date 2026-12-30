"""Comprehensive tests for Event Hosting Access, organizer invitations, and workspace gating."""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from starlette.requests import Request

from fastapi_app import app
from portal import rate_limit
from portal.auth import (
    create_user_token,
    decode_token,
    generate_admin_csrf_token,
    get_access_flags,
    hash_password,
    verify_password,
)
from portal.config import settings
from portal.database import (
    configure,
    create_auth_token,
    create_event,
    create_room,
    create_user,
    delete_user,
    dispose,
    get_session,
    get_user_by_id,
    init_db,
    set_event_membership,
    set_room_membership,
    update_user,
    update_user_active,
)
from portal.models import AuthToken, User, utc_now
from portal.workspace_routing import management_template_context

os.environ["BOOTH_ACCESS_TOKEN"] = ""
CSRF_TOKEN = "test-csrf-token"
CSRF_COOKIES = {"admin_csrf": CSRF_TOKEN}
CSRF_HEADERS = {"X-CSRF-Token": CSRF_TOKEN}


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def create_hosting_invite(session, user_id: int, expires_in_seconds: int = 3600) -> tuple[str, AuthToken]:
    """Helper to create a hosting invite token with SHA-256 digest in DB and return (raw_token, auth_token)."""
    raw_token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    tok = await create_auth_token(
        session,
        user_id=user_id,
        token_type="hosting_invite",
        jti=digest,
        expires_in_seconds=expires_in_seconds,
    )
    return raw_token, tok


def create_mock_request(path: str = "/admin/", cookies: dict | None = None, headers: dict | None = None) -> Request:
    raw_headers = []
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        raw_headers.append((b"cookie", cookie_str.encode("latin-1")))
    if headers:
        for k, v in headers.items():
            raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "headers": raw_headers,
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
        "scheme": "http",
        "state": {},
    }
    return Request(scope)


@pytest.mark.anyio
@pytest.mark.parametrize("lazy", [False, True], ids=["configure", "lazy"])
async def test_sqlite_busy_timeout_before_wal(monkeypatch, lazy: bool):
    """Trace a fresh connection so the check covers the PRAGMAs SQLite actually executes."""
    await dispose()
    statements: list[str] = []
    connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    monkeypatch.setattr(settings, "database_url", "sqlite+aiosqlite://")
    if not lazy:
        configure(settings.database_url)
    async with get_session() as session:
        await session.scalar(select(1))

    assert "PRAGMA foreign_keys=ON" in statements
    assert statements.index("PRAGMA busy_timeout=5000") < statements.index("PRAGMA journal_mode=WAL")


@pytest.mark.anyio
async def test_get_admin_flags_room_owner_and_coordinator():
    """Review 7 A1: Owner and coordinator of the same room on a route with only room_id."""
    async with get_session() as session:
        owner = await create_user(
            session,
            email="owner_coord@example.com",
            display_name="Owner Coord",
            password_hash=hash_password("pw123"),
            email_verified=True,
        )
        event = await create_event(session, slug="shared-ev", display_name="Shared")
        room = await create_room(session, event_id=event.id, display_name="Main Room")
        await set_event_membership(session, user_id=owner.id, event_id=event.id, role="event_owner")
        await set_room_membership(session, user_id=owner.id, room_id=room.id, role="room_coordinator")

    token = create_user_token(user_id=owner.id, email=owner.email)
    req = create_mock_request("/admin/rooms/1/", cookies={"user_token": token})

    # Route with only room_id passed:
    flags = await get_access_flags(req, event_id=None, room_id=room.id)
    assert flags["is_room_coordinator"] is True
    assert flags["is_event_owner"] is True
    assert flags["is_admin"] is False


@pytest.mark.anyio
async def test_template_context_does_not_overwrite_event_scoped_owner_flag():
    """Review 7 A2: Context processor does not inject is_event_owner and overwrite route flags."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="host_user@example.com",
            display_name="Host User",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
    token = create_user_token(user_id=user.id, email=user.email)
    req = create_mock_request("/workspace/events/1/", cookies={"user_token": token})

    ctx = management_template_context(req)
    assert "is_event_owner" not in ctx
    assert ctx["can_host"] is False
    assert ctx["is_workspace"] is False

    req.state.principal = {"can_host": True, "is_admin": False}
    req.state.is_workspace = True
    ctx_resolved = management_template_context(req)
    assert ctx_resolved["can_host"] is True
    assert ctx_resolved["is_workspace"] is True


@pytest.mark.anyio
async def test_invite_acceptance_flow_and_primitive_copying():
    """Review 7 A3: Acceptance flow copies primitives safely, sets single cookie, marks token used."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="invited@example.com",
            display_name="Invited Stub",
            password_hash=None,
            email_verified=False,
            can_host=False,
        )
        raw_token, tok = await create_hosting_invite(session, user.id, 3600)

    async with client() as http:
        # GET form
        resp_get = await http.get(f"/invite/accept/{raw_token}")
        assert resp_get.status_code == 200
        assert "Create Account & Go to Workspace" in resp_get.text

        # A password longer than 72 bytes is rejected without using the token
        resp_long = await http.post(
            f"/invite/accept/{raw_token}",
            data={"display_name": "Invited Organizer", "password": "a" * 80, "password_confirm": "a" * 80},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp_long.status_code == 400
        assert "Password must be at most 72 bytes." in resp_long.text

        # POST accept
        resp_post = await http.post(
            f"/invite/accept/{raw_token}",
            data={
                "display_name": "Invited Organizer",
                "password": "ValidPassword123!",
                "password_confirm": "ValidPassword123!",
            },
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp_post.status_code == 303
        assert resp_post.headers["location"] == "/workspace/"
        assert "user_token" in resp_post.cookies

        # Verify DB user state
        async with get_session() as session:
            updated_user = await get_user_by_id(session, user.id)
            assert updated_user.can_host is True
            assert updated_user.email_verified is True
            assert updated_user.password_hash is not None
            assert updated_user.display_name == "Invited Organizer"

            # Token marked used and stored only as digest
            used_tok = await session.get(AuthToken, tok.id)
            assert used_tok.is_used is True
            assert used_tok.jti != raw_token
            assert used_tok.jti == hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

        # Re-using the token fails (GET shows invalid/expired message, POST returns 400)
        resp_reuse = await http.get(f"/invite/accept/{raw_token}")
        assert resp_reuse.status_code == 200
        assert "invalid or has expired" in resp_reuse.text.lower()

        resp_reuse_post = await http.post(
            f"/invite/accept/{raw_token}",
            data={"password": "AnotherPassword123!", "password_confirm": "AnotherPassword123!"},
            headers={"Origin": "http://test"},
        )
        assert resp_reuse_post.status_code == 400


@pytest.mark.anyio
async def test_invite_accept_page_renders_accessible_password_toggles():
    """New-account invite branch shows a show/hide toggle per password field (#1318)."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="toggle-invite@example.com",
            display_name="Toggle Invite",
            password_hash=None,
            email_verified=False,
            can_host=False,
        )
        raw_token, _tok = await create_hosting_invite(session, user.id, 3600)

    async with client() as http:
        resp_get = await http.get(f"/invite/accept/{raw_token}")
    assert resp_get.status_code == 200
    content = resp_get.text

    assert content.count('class="password-input-wrapper"') == 2
    assert "js/password-toggle.js" in content
    assert (
        '<button type="button" id="toggle-password" class="password-toggle-btn" '
        'aria-label="Show password" aria-controls="password"' in content
    )
    assert (
        '<button type="button" id="toggle-password-confirm" class="password-toggle-btn" '
        'aria-label="Show password" aria-controls="password_confirm"' in content
    )
    assert "password-toggle-icon--hide hidden" in content


@pytest.mark.anyio
async def test_invite_accept_page_existing_user_has_password_toggle():
    async with get_session() as session:
        user = await create_user(
            session,
            email="toggle-invite-existing@example.com",
            display_name="Toggle Existing",
            password_hash=hash_password("existing-pass-123"),
            email_verified=True,
            can_host=False,
        )
        raw_token, _tok = await create_hosting_invite(session, user.id, 3600)

    async with client() as http:
        resp = await http.get(f"/invite/accept/{raw_token}")
    assert resp.status_code == 200
    assert "Enter your password to accept the invitation" in resp.text
    assert resp.text.count('class="password-input-wrapper"') == 1
    assert (
        '<button type="button" id="toggle-password" class="password-toggle-btn" '
        'aria-label="Show password" aria-controls="password"' in resp.text
    )


@pytest.mark.anyio
async def test_revoked_user_accepts_invite_restores_access():
    """When a user with revoked hosting accepts an invitation, revoked_at and requested_at are cleared and event access is restored."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="was_revoked@example.com",
            display_name="Previously Revoked",
            password_hash=hash_password("ValidPassword123!"),
            email_verified=True,
            can_host=False,
            hosting_revoked_at=utc_now(),
            hosting_requested_at=utc_now(),
        )
        ev = await create_event(session, slug="rev-restored-ev", display_name="Restored Event")
        await set_event_membership(session, user_id=user.id, event_id=ev.id, role="event_owner")
        raw_token, tok = await create_hosting_invite(session, user.id, 3600)
        user_id = user.id
        event_id = ev.id

    async with client() as http:
        # POST accept invitation with existing password
        resp = await http.post(
            f"/invite/accept/{raw_token}",
            data={"password": "ValidPassword123!"},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/workspace/"
        cookie = resp.cookies.get("user_token")
        assert cookie is not None

        # Verify DB state: can_host is True, hosting_revoked_at is None, hosting_requested_at is None
        async with get_session() as session:
            updated = await get_user_by_id(session, user_id)
            assert updated.can_host is True
            assert updated.hosting_revoked_at is None
            assert updated.hosting_requested_at is None

        # User can now access their event without being redirected with hosting_revoked
        ev_resp = await http.get(
            f"/workspace/events/{event_id}/", cookies={"user_token": cookie}, follow_redirects=False
        )
        assert ev_resp.status_code == 200


@pytest.mark.anyio
async def test_inactive_user_cannot_be_invited_or_redeem():
    """Inactive users cannot be invited or redeem an invite."""
    async with get_session() as session:
        admin = await create_user(session, email="admin@example.com", display_name="Admin", is_admin=True)
        inactive = await create_user(
            session,
            email="inactive@example.com",
            display_name="Inactive",
            password_hash=hash_password("pw123"),
            is_active=False,
        )
        raw_token, tok = await create_hosting_invite(session, inactive.id, 3600)

    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
    session_id = decode_token(admin_token)["jti"]
    admin_csrf_token = generate_admin_csrf_token(str(session_id))
    admin_csrf_cookies = {"admin_csrf": admin_csrf_token}

    async with client() as http:
        # Attempt to invite inactive user -> 400
        res_invite = await http.post(
            "/admin/users/invite",
            data={"email": "inactive@example.com", "csrf_token": admin_csrf_token},
            cookies={"user_token": admin_token, **admin_csrf_cookies},
            headers={"Origin": "http://test"},
        )
        assert res_invite.status_code == 400, res_invite.text
        assert "inactive" in res_invite.text.lower() or "reactivate" in res_invite.text.lower()

        # Inactive user attempts redemption -> 403
        res_redeem = await http.post(
            f"/invite/accept/{raw_token}",
            data={"password": "ValidPassword123!", "password_confirm": "ValidPassword123!"},
            headers={"Origin": "http://test"},
        )
        assert res_redeem.status_code == 403
        assert "deactivated" in res_redeem.text.lower()

        # Granting hosting to inactive user is blocked -> 400
        res_grant = await http.post(
            f"/admin/users/{inactive.id}/hosting",
            data={"action": "grant", "csrf_token": admin_csrf_token},
            cookies={"user_token": admin_token, **admin_csrf_cookies},
            headers={"Origin": "http://test"},
        )
        assert res_grant.status_code == 400
        assert "reactivate this account first" in res_grant.text.lower()

        # Revoking hosting from inactive user who has can_host is permitted -> 303
        async with get_session() as session:
            await session.execute(User.__table__.update().where(User.id == inactive.id).values(can_host=True))
        res_revoke = await http.post(
            f"/admin/users/{inactive.id}/hosting",
            data={"action": "revoke", "csrf_token": admin_csrf_token},
            cookies={"user_token": admin_token, **admin_csrf_cookies},
            headers={"Origin": "http://test"},
        )
        assert res_revoke.status_code == 303
        async with get_session() as session:
            rechecked = await get_user_by_id(session, inactive.id)
            assert rechecked.can_host is False
            assert rechecked.hosting_revoked_at is not None


@pytest.mark.anyio
async def test_toggle_hosting_on_stub_user_rejected():
    """Directly granting hosting to stub user via toggle endpoint is rejected."""
    async with get_session() as session:
        admin = await create_user(session, email="admin@example.com", display_name="Admin", is_admin=True)
        stub = await create_user(session, email="stub@example.com", display_name="Stub", password_hash=None)
        stub_id = stub.id

    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
    csrf_session_id = decode_token(admin_token)["jti"]
    csrf_token = generate_admin_csrf_token(str(csrf_session_id))
    csrf_cookies = {"admin_csrf": csrf_token}
    async with client() as http:
        resp = await http.post(
            f"/admin/users/{stub_id}/hosting",
            data={"action": "grant", "csrf_token": csrf_token},
            cookies={"user_token": admin_token, **csrf_cookies},
            headers={"Origin": "http://test"},
        )
        assert resp.status_code == 400
        assert "finished setting up their account" in resp.text.lower()


@pytest.mark.anyio
async def test_toggle_hosting_deletes_pending_tokens():
    """Toggling hosting on registered user deletes any pending invite tokens."""
    async with get_session() as session:
        admin = await create_user(session, email="admin@example.com", display_name="Admin", is_admin=True)
        user = await create_user(
            session,
            email="reg@example.com",
            display_name="Registered",
            password_hash=hash_password("pw123"),
            can_host=False,
        )
        await create_auth_token(session, user_id=user.id, token_type="hosting_invite", expires_in_seconds=3600)
        user_id = user.id

    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
    csrf_session_id = decode_token(admin_token)["jti"]
    csrf_token = generate_admin_csrf_token(str(csrf_session_id))
    csrf_cookies = {"admin_csrf": csrf_token}
    async with client() as http:
        resp = await http.post(
            f"/admin/users/{user_id}/hosting",
            data={"action": "grant", "csrf_token": csrf_token},
            cookies={"user_token": admin_token, **csrf_cookies},
            headers={"Origin": "http://test"},
        )
        assert resp.status_code == 303

    async with get_session() as session:
        u = await get_user_by_id(session, user_id)
        assert u.can_host is True
        tokens = (
            await session.execute(
                AuthToken.__table__.select().where(
                    AuthToken.user_id == user_id,
                    AuthToken.token_type == "hosting_invite",
                )
            )
        ).fetchall()
        assert len(tokens) == 0


@pytest.mark.anyio
async def test_invite_cancel_and_resend():
    """Cancel and resend invite endpoints work and require same-origin."""
    async with get_session() as session:
        admin = await create_user(session, email="admin@example.com", display_name="Admin", is_admin=True)
        user = await create_user(session, email="pending@example.com", display_name="Pending", password_hash=None)
        tok = await create_auth_token(session, user_id=user.id, token_type="hosting_invite", expires_in_seconds=10)
        token_id = tok.id

    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
    csrf_session_id = decode_token(admin_token)["jti"]
    csrf_token = generate_admin_csrf_token(str(csrf_session_id))
    csrf_cookies = {"admin_csrf": csrf_token}

    async with client() as http:
        # Cross origin rejected
        resp_bad_origin = await http.post(
            f"/admin/users/invite/{token_id}/resend",
            cookies={"user_token": admin_token, **csrf_cookies},
            headers={"Origin": "http://evil.com", "X-CSRF-Token": csrf_token},
        )
        assert resp_bad_origin.status_code == 400

        # Resend works with same-origin
        resp_resend = await http.post(
            f"/admin/users/invite/{token_id}/resend",
            cookies={"user_token": admin_token, **csrf_cookies},
            headers={"Origin": "http://test", "X-CSRF-Token": csrf_token},
        )
        assert resp_resend.status_code == 303

        # Cancel works
        resp_cancel = await http.post(
            f"/admin/users/invite/{token_id}/cancel",
            cookies={"user_token": admin_token, **csrf_cookies},
            headers={"Origin": "http://test", "X-CSRF-Token": csrf_token},
        )
        assert resp_cancel.status_code == 303

    async with get_session() as session:
        tok_in_db = await session.get(AuthToken, token_id)
        assert tok_in_db is None


@pytest.mark.anyio
@pytest.mark.usefixtures("auto_csrf")
async def test_invite_redirect_context_and_fallback():
    """Verify resend and cancel redirects preserve user detail and hosting access referrers or fall back."""
    from sqlalchemy import select

    async with get_session() as session:
        admin = await create_user(session, email="admin_redir@example.com", display_name="Admin Redir", is_admin=True)
        user = await create_user(
            session, email="pending_redir@example.com", display_name="Pending Redir", password_hash=None
        )
        tok = await create_auth_token(session, user_id=user.id, token_type="hosting_invite", expires_in_seconds=3600)
        token_id = tok.id
        user_id = user.id

    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)

    async with client() as http:
        # 1. Resend from user detail page -> returns to user detail with success=invite_resent
        resp_resend_user = await http.post(
            f"/admin/users/invite/{token_id}/resend",
            cookies={"user_token": admin_token},
            headers={"Origin": "http://test", "Referer": f"http://test/admin/users/{user_id}/"},
        )
        assert resp_resend_user.status_code == 303
        assert resp_resend_user.headers["location"] == f"/admin/users/{user_id}/?success=invite_resent"

    # Get the regenerated token for further tests
    async with get_session() as session:
        tok_stmt = select(AuthToken).where(AuthToken.user_id == user_id, AuthToken.token_type == "hosting_invite")
        new_tok = (await session.execute(tok_stmt)).scalar_one()
        new_token_id = new_tok.id

    async with client() as http:
        # 2. Resend fallback: missing Referer -> falls back to /admin/users/?success=invite_resent
        resp_resend_fallback = await http.post(
            f"/admin/users/invite/{new_token_id}/resend",
            cookies={"user_token": admin_token},
            headers={"Origin": "http://test"},
        )
        assert resp_resend_fallback.status_code == 303
        assert resp_resend_fallback.headers["location"] == "/admin/users/?success=invite_resent"

    # Get another regenerated token
    async with get_session() as session:
        tok_stmt = select(AuthToken).where(AuthToken.user_id == user_id, AuthToken.token_type == "hosting_invite")
        new_tok2 = (await session.execute(tok_stmt)).scalar_one()
        new_token_id2 = new_tok2.id

    async with client() as http:
        # 3. User-ID prefix collision: Referer for /admin/users/{user_id}0/ -> falls back to /admin/users/?success=invite_resent
        resp_resend_collision = await http.post(
            f"/admin/users/invite/{new_token_id2}/resend",
            cookies={"user_token": admin_token},
            headers={"Origin": "http://test", "Referer": f"http://test/admin/users/{user_id}0/"},
        )
        assert resp_resend_collision.status_code == 303
        assert resp_resend_collision.headers["location"] == "/admin/users/?success=invite_resent"

    # Get another regenerated token for cancel tests
    async with get_session() as session:
        tok_stmt = select(AuthToken).where(AuthToken.user_id == user_id, AuthToken.token_type == "hosting_invite")
        cancel_tok = (await session.execute(tok_stmt)).scalar_one()
        cancel_token_id = cancel_tok.id

    async with client() as http:
        # 4. Cancel from user detail page -> returns to user detail with success=invite_cancelled
        resp_cancel_user = await http.post(
            f"/admin/users/invite/{cancel_token_id}/cancel",
            cookies={"user_token": admin_token},
            headers={"Origin": "http://test", "Referer": f"http://test/admin/users/{user_id}/"},
        )
        assert resp_cancel_user.status_code == 303
        assert resp_cancel_user.headers["location"] == f"/admin/users/{user_id}/?success=invite_cancelled"

    # Create fresh tokens for hosting access cancel and fallback cancel
    async with get_session() as session:
        tok_ha = await create_auth_token(session, user_id=user_id, token_type="hosting_invite", expires_in_seconds=3600)
        tok_ha_id = tok_ha.id

    async with client() as http:
        # 5. Cancel from Hosting Access page -> returns to /admin/hosting-access/?success=invite_cancelled
        resp_cancel_ha = await http.post(
            f"/admin/users/invite/{tok_ha_id}/cancel",
            cookies={"user_token": admin_token},
            headers={"Origin": "http://test", "Referer": "http://test/admin/hosting-access/"},
        )
        assert resp_cancel_ha.status_code == 303
        assert resp_cancel_ha.headers["location"] == "/admin/hosting-access/?success=invite_cancelled"

    async with get_session() as session:
        tok_fb = await create_auth_token(session, user_id=user_id, token_type="hosting_invite", expires_in_seconds=3600)
        tok_fb_id = tok_fb.id

    async with client() as http:
        # 6. Cancel fallback: missing or unrecognized Referer -> falls back to /admin/users/?success=invite_cancelled
        resp_cancel_fb = await http.post(
            f"/admin/users/invite/{tok_fb_id}/cancel",
            cookies={"user_token": admin_token},
            headers={"Origin": "http://test"},
        )
        assert resp_cancel_fb.status_code == 303
        assert resp_cancel_fb.headers["location"] == "/admin/users/?success=invite_cancelled"


@pytest.mark.anyio
@pytest.mark.usefixtures("auto_csrf")
async def test_invite_redirect_malformed_referer():
    """Verify resend and cancel safely fall back to default when given a malformed Referer URL."""
    from sqlalchemy import select

    async with get_session() as session:
        admin = await create_user(
            session, email="admin_malformed@example.com", display_name="Admin Malformed", is_admin=True
        )
        user = await create_user(
            session, email="pending_malformed@example.com", display_name="Pending Malformed", password_hash=None
        )
        tok = await create_auth_token(session, user_id=user.id, token_type="hosting_invite", expires_in_seconds=3600)
        token_id = tok.id
        user_id = user.id

    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)

    async with client() as http:
        # 1. Resend with malformed Referer -> falls back to /admin/users/?success=invite_resent
        resp_resend = await http.post(
            f"/admin/users/invite/{token_id}/resend",
            cookies={"user_token": admin_token},
            headers={"Origin": "http://test", "Referer": "http://["},
        )
        assert resp_resend.status_code == 303
        assert resp_resend.headers["location"] == "/admin/users/?success=invite_resent"

    # Get the regenerated token for cancel test
    async with get_session() as session:
        tok_stmt = select(AuthToken).where(AuthToken.user_id == user_id, AuthToken.token_type == "hosting_invite")
        new_tok = (await session.execute(tok_stmt)).scalar_one()
        new_token_id = new_tok.id

    async with client() as http:
        # 2. Cancel with malformed Referer -> falls back to /admin/users/?success=invite_cancelled
        resp_cancel = await http.post(
            f"/admin/users/invite/{new_token_id}/cancel",
            cookies={"user_token": admin_token},
            headers={"Origin": "http://test", "Referer": "http://["},
        )
        assert resp_cancel.status_code == 303
        assert resp_cancel.headers["location"] == "/admin/users/?success=invite_cancelled"


@pytest.mark.anyio
async def test_demo_request_hosting_rate_limit_and_user_flag():
    """Demo request enforces rate limits, strips CRLF, ignores spoofed user_id, leaves hosting_requested_at alone."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="requester@example.com",
            display_name="Requester",
            password_hash=hash_password("pw123"),
            email_verified=True,
        )
        user_id = user.id

    token = create_user_token(user_id=user_id, email="requester@example.com")

    async with client() as http:
            # 1. Normal submission
            res1 = await http.post(
                "/api/request-demo",
                json={
                    "firstName": "Jane\r\n",
                    "lastName": "Doe",
                    "email": "requester@example.com",
                    "companyName": "Acme\nCorp",
                    "notes": "Conference\r\nTesting",
                    "user_id": 99999,  # spoofed, must be ignored
                    "source": "spoofed_source",
                },
                cookies={"user_token": token},
            )
            assert res1.status_code == 200
            assert res1.json()["ok"] is True
            # The rendered outbox message contains the cleaned form values.
            from portal.crypto import decrypt_val
            from portal.models import EmailDelivery
            async with get_session() as session:
                delivery = await session.scalar(select(EmailDelivery).order_by(EmailDelivery.id.desc()))
            assert delivery is not None
            body = decrypt_val(delivery.encrypted_html) or ""
            assert "\r" not in body and "Jane" in body and "Acme Corp" in body

            # Hosting access is requested from the Account page form, not the demo form
            async with get_session() as session:
                u1 = await get_user_by_id(session, user_id)
                assert u1.hosting_requested_at is None

            # 2. Second submission should succeed
            res2 = await http.post(
                "/api/request-demo",
                json={
                    "firstName": "Jane",
                    "lastName": "Doe",
                    "email": "requester@example.com",
                    "companyName": "Acme Corp",
                    "notes": "More Testing",
                },
                cookies={"user_token": token},
            )
            assert res2.status_code == 200

            async with get_session() as session:
                u2 = await get_user_by_id(session, user_id)
                assert u2.hosting_requested_at is None

            # 3. Third submission
            res3 = await http.post(
                "/api/request-demo",
                json={
                    "firstName": "Jane",
                    "lastName": "Doe",
                    "email": "requester@example.com",
                    "companyName": "Acme Corp",
                    "notes": "Third",
                },
                cookies={"user_token": token},
            )
            assert res3.status_code == 200

            # 4. Fourth submission from same email exceeds 3/hr limit -> 429
            res4 = await http.post(
                "/api/request-demo",
                json={
                    "firstName": "Jane",
                    "lastName": "Doe",
                    "email": "requester@example.com",
                    "companyName": "Acme Corp",
                    "notes": "Fourth",
                },
                cookies={"user_token": token},
            )
            assert res4.status_code == 429
            assert "too many" in res4.json()["detail"].lower()


@pytest.mark.anyio
async def test_rotating_forwarded_headers_cannot_evade_demo_request_ip_limit():
    """Rotating X-Forwarded-For headers cannot evade the 20 req/hr IP rate limit on /api/request-demo."""
    rate_limit._rates.clear()
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("192.0.2.10", 12345)),
        base_url="http://test",
    ) as http:
        for i in range(20):
            res = await http.post(
                "/api/request-demo",
                json={
                    "firstName": "Jane",
                    "lastName": "Doe",
                    "email": f"ip_test_requester_{i}@example.com",
                    "companyName": "Acme Corp",
                },
                headers={"X-Forwarded-For": f"198.51.100.{i}"},
            )
            assert res.status_code == 200
            assert res.json()["ok"] is True

        # 21st request from the same peer must be rate limited even with a new forged header
        res21 = await http.post(
            "/api/request-demo",
            json={
                "firstName": "Jane",
                "lastName": "Doe",
                "email": "ip_test_requester_21@example.com",
                "companyName": "Acme Corp",
            },
            headers={"X-Forwarded-For": "198.51.100.99"},
        )
        assert res21.status_code == 429
        assert "too many" in res21.json()["detail"].lower()


@pytest.mark.anyio
async def test_rotating_forwarded_headers_cannot_evade_event_create_limit():
    """Rotating X-Forwarded-For headers cannot evade the 10 req/min limit on event creation.

    Verifies that the rate limit:
    1. Rejects spoofed X-Forwarded-For headers and blocks a peer once quota is exhausted.
    2. Is enforced per client IP rather than per account, so switching user tokens on the
       same peer is still blocked.
    3. Blocks subsequent requests from the exhausted peer even without forwarding headers.
    4. Isolates peers, so a separate client peer with its own account is not blocked.
    """
    rate_limit._rates.clear()
    async with get_session() as session:
        host1 = await create_user(
            session,
            email="rate_limit_creator_1@example.com",
            display_name="Rate Limit Creator 1",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
        host2 = await create_user(
            session,
            email="rate_limit_creator_2@example.com",
            display_name="Rate Limit Creator 2",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
        host3 = await create_user(
            session,
            email="rate_limit_creator_3@example.com",
            display_name="Rate Limit Creator 3",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
        host1_id = host1.id
        host2_id = host2.id
        host3_id = host3.id

    token1 = create_user_token(user_id=host1_id, email="rate_limit_creator_1@example.com")
    token2 = create_user_token(user_id=host2_id, email="rate_limit_creator_2@example.com")
    token3 = create_user_token(user_id=host3_id, email="rate_limit_creator_3@example.com")

    csrf1 = generate_admin_csrf_token(str(decode_token(token1)["jti"]))
    csrf2 = generate_admin_csrf_token(str(decode_token(token2)["jti"]))
    csrf3 = generate_admin_csrf_token(str(decode_token(token3)["jti"]))

    # Peer A consumes its 10 requests using host1 account
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("192.0.2.30", 12345)),
        base_url="http://test",
    ) as http_peer_a:
        for i in range(10):
            resp = await http_peer_a.post(
                "/workspace/setup",
                data={
                    "display_name": f"Event {i}",
                    "slug": f"unique-event-slug-{i}",
                    "csrf_token": csrf1,
                },
                cookies={"user_token": token1, "admin_csrf": csrf1},
                headers={"X-Forwarded-For": f"198.51.100.{i}"},
                follow_redirects=False,
            )
            assert resp.status_code == 303

        # 11th request from Peer A uses a second hosting account (token2) and a new forged header;
        # must still be rate-limited because the limit is per client IP, not per account.
        resp11 = await http_peer_a.post(
            "/workspace/setup",
            data={
                "display_name": "Event 11",
                "slug": "unique-event-slug-11",
                "csrf_token": csrf2,
            },
            cookies={"user_token": token2, "admin_csrf": csrf2},
            headers={"X-Forwarded-For": "198.51.100.99"},
            follow_redirects=False,
        )
        assert resp11.status_code == 429
        assert "rate limit exceeded" in resp11.text.lower()

        # Subsequent request from Peer A without any forwarding header using token1
        # must also be rate-limited (429) since Peer A's quota is exhausted.
        resp12 = await http_peer_a.post(
            "/workspace/setup",
            data={
                "display_name": "Event 12",
                "slug": "unique-event-slug-12",
                "csrf_token": csrf1,
            },
            cookies={"user_token": token1, "admin_csrf": csrf1},
            follow_redirects=False,
        )
        assert resp12.status_code == 429
        assert "rate limit exceeded" in resp12.text.lower()

    # Distinct Peer B with its own account (token3) is NOT affected by Peer A reaching its limit
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("192.0.2.31", 12345)),
        base_url="http://test",
    ) as http_peer_b:
        resp_peer_b = await http_peer_b.post(
            "/workspace/setup",
            data={
                "display_name": "Peer B Event",
                "slug": "unique-event-peer-b",
                "csrf_token": csrf3,
            },
            cookies={"user_token": token3, "admin_csrf": csrf3},
            follow_redirects=False,
        )
        assert resp_peer_b.status_code == 303


@pytest.mark.anyio
async def test_rate_limit_ordering_on_event_creation():
    """Review 6 A2: Slug pre-check must run before rate limiter so slug collision does not consume quota."""
    async with get_session() as session:
        host = await create_user(
            session,
            email="host@example.com",
            display_name="Host",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
        await create_event(session, slug="existing-slug", display_name="Existing Event")
        host_id = host.id

    token = create_user_token(user_id=host_id, email="host@example.com")
    csrf_session_id = decode_token(token)["jti"]
    csrf_token = generate_admin_csrf_token(str(csrf_session_id))
    csrf_cookies = {"admin_csrf": csrf_token}

    async with client() as http:
        # Submit duplicate slug multiple times
        for _ in range(12):
            resp = await http.post(
                "/workspace/setup",
                data={
                    "display_name": "My New Event",
                    "slug": "existing-slug",
                    "csrf_token": csrf_token,
                },
                cookies={"user_token": token, **csrf_cookies},
            )
            assert resp.status_code == 400
            assert "already exists" in resp.text

        # Now submit a unique valid slug - must NOT be rate limited!
        resp_valid = await http.post(
            "/workspace/setup",
            data={
                "display_name": "Unique Event",
                "slug": "unique-event",
                "csrf_token": csrf_token,
            },
            cookies={"user_token": token, **csrf_cookies},
            follow_redirects=False,
        )
        assert resp_valid.status_code == 303
        assert resp_valid.headers["location"].startswith("/workspace/events/")


@pytest.mark.anyio
async def test_non_host_redirected_to_account_with_error():
    """User without hosting access is redirected from setup with error parameter."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="plain@example.com",
            display_name="Plain User",
            password_hash=hash_password("pw123"),
            can_host=False,
        )
        user_id = user.id

    token = create_user_token(user_id=user_id, email="plain@example.com")
    async with client() as http:
        # GET /workspace/setup
        resp_get = await http.get("/workspace/setup", cookies={"user_token": token}, follow_redirects=False)
        assert resp_get.status_code == 303
        assert resp_get.headers["location"] == "/account?error=hosting_access_required"

        # POST /workspace/setup
        resp_post = await http.post(
            "/workspace/setup",
            data={"display_name": "Forbidden Event"},
            cookies={"user_token": token},
            follow_redirects=False,
        )
        assert resp_post.status_code == 303
        assert resp_post.headers["location"] == "/account?error=hosting_access_required"


@pytest.mark.anyio
async def test_zero_event_host_blocked_from_model_downloads():
    """Host who does not own any events cannot trigger model downloads."""
    async with get_session() as session:
        host = await create_user(
            session,
            email="zero_host@example.com",
            display_name="Zero Host",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
        host_id = host.id

    token = create_user_token(user_id=host_id, email="zero_host@example.com")
    async with client() as http:
        resp = await http.post("/workspace/models/supertonic/trigger_download", cookies={"user_token": token})
        assert resp.status_code == 403


@pytest.mark.anyio
async def test_supertonic_download_trigger_accepts_csrf_for_event_owner():
    from unittest.mock import patch

    async with get_session() as session:
        host = await create_user(
            session,
            email="supertonic-csrf-host@example.com",
            display_name="Supertonic Host",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
        event = await create_event(session, slug="supertonic-csrf-event", display_name="Supertonic Event")
        await set_event_membership(session, user_id=host.id, event_id=event.id, role="event_owner")
        user_id, email = host.id, host.email

    token = create_user_token(user_id=user_id, email=email)
    csrf_session_id = decode_token(token)["jti"]
    csrf_token = generate_admin_csrf_token(str(csrf_session_id))
    csrf_cookies = {"admin_csrf": csrf_token}
    csrf_headers = {"X-CSRF-Token": csrf_token}

    with patch("portal.tts.providers.supertonic.trigger_supertonic_download") as trigger:
        async with client() as http:
            response = await http.post(
                "/workspace/models/supertonic/trigger_download",
                cookies={"user_token": token, **csrf_cookies},
                headers=csrf_headers,
            )

    assert response.status_code == 200
    assert response.json() == {"status": "started"}
    trigger.assert_called_once_with()


@pytest.mark.anyio
async def test_model_download_trigger_rejects_missing_csrf():
    async with get_session() as session:
        host = await create_user(
            session,
            email="missing-csrf-host@example.com",
            display_name="Missing CSRF Host",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
        event = await create_event(session, slug="missing-csrf-event", display_name="Missing CSRF Event")
        await set_event_membership(session, user_id=host.id, event_id=event.id, role="event_owner")
        user_id, email = host.id, host.email

    token = create_user_token(user_id=user_id, email=email)

    async with client() as http:
        supertonic = await http.post(
            "/workspace/models/supertonic/trigger_download",
            cookies={"user_token": token},
        )

    assert supertonic.status_code == 403


@pytest.mark.anyio
async def test_new_event_button_visibility():
    """Base, dashboard, and event list templates hide '+ New event' for non-hosts."""
    async with get_session() as session:
        non_host = await create_user(
            session,
            email="nonhost@example.com",
            display_name="Non Host",
            password_hash=hash_password("pw123"),
            can_host=False,
        )
        host = await create_user(
            session,
            email="host_btn@example.com",
            display_name="Host Btn",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
        non_host_id = non_host.id
        host_id = host.id

    token_non_host = create_user_token(user_id=non_host_id, email="nonhost@example.com")
    token_host = create_user_token(user_id=host_id, email="host_btn@example.com")

    async with client() as http:
        # Non-host on account page sees Request access; My events has no New event button
        res_nh_account = await http.get("/account", cookies={"user_token": token_non_host})
        assert res_nh_account.status_code == 200
        assert 'href="/account/hosting-request"' in res_nh_account.text
        res_nh_events = await http.get("/workspace/", cookies={"user_token": token_non_host})
        assert res_nh_events.status_code == 200
        assert 'href="/workspace/setup"' not in res_nh_events.text

        # Host on account page sees Go to My events; My events has the New event button
        res_h_account = await http.get("/account", cookies={"user_token": token_host})
        assert res_h_account.status_code == 200
        assert "Go to My events" in res_h_account.text
        res_h_my_events = await http.get("/workspace/", cookies={"user_token": token_host})
        assert 'href="/workspace/setup" class="me-new-event"' in res_h_my_events.text

        # Host on workspace sees + New event button
        res_h_events = await http.get("/workspace/events/", cookies={"user_token": token_host})
        assert res_h_events.status_code == 200
        assert "+ New event" in res_h_events.text

    # User whose hosting access is revoked (can_host=False, hosting_revoked_at set) and owns an existing event:
    async with get_session() as session:
        revoked_owner = await create_user(
            session,
            email="revoked@example.com",
            display_name="Revoked Owner",
            password_hash=hash_password("pw123"),
            can_host=False,
            hosting_revoked_at=utc_now(),
        )
        ev = await create_event(session, slug="existing-ev", display_name="Existing Event")
        await set_event_membership(session, user_id=revoked_owner.id, event_id=ev.id, role="event_owner")
        revoked_id = revoked_owner.id
        event_id = ev.id

    token_revoked = create_user_token(user_id=revoked_id, email="revoked@example.com")
    csrf_session_id = decode_token(token_revoked)["jti"]
    csrf_token = generate_admin_csrf_token(str(csrf_session_id))
    csrf_cookies = {"admin_csrf": csrf_token}
    async with client() as http:
        # 1. My events still links to the owned event (Issue #761: revocation does not block access to owned events)
        res_rev_events = await http.get("/workspace/", cookies={"user_token": token_revoked})
        assert res_rev_events.status_code == 200
        assert f'href="/workspace/events/{event_id}/" class="me-action">Manage event</a>' in res_rev_events.text
        assert 'href="/workspace/setup"' not in res_rev_events.text
        res_rev_account = await http.get("/account", cookies={"user_token": token_revoked})
        assert res_rev_account.status_code == 200
        # 2. Hosting events card says access was removed and offers Request access again
        assert "Hosting access was removed" in res_rev_account.text
        assert 'href="/account/hosting-request"' in res_rev_account.text

        # 3. Can access their already created event (NOT blocked)
        res_ev = await http.get(
            f"/workspace/events/{event_id}/", cookies={"user_token": token_revoked}, follow_redirects=False
        )
        assert res_ev.status_code == 200

        # 4. API request to event returns 200
        res_api = await http.get(
            f"/workspace/events/{event_id}/",
            cookies={"user_token": token_revoked},
            headers={"Accept": "application/json"},
        )
        assert res_api.status_code == 200

        # 5. But cannot create new events
        res_create = await http.post(
            "/workspace/events/",
            data={
                "slug": "new-blocked",
                "display_name": "Blocked",
                "csrf_token": csrf_token,
            },
            cookies={"user_token": token_revoked, **csrf_cookies},
            headers={
                "Origin": "http://test",
                "X-CSRF-Token": csrf_token,
            },
            follow_redirects=False,
        )
        assert res_create.status_code == 303
        assert res_create.headers["location"] == "/account?error=hosting_revoked"

        res_create_api = await http.post(
            "/workspace/events/",
            json={"slug": "new-blocked", "display_name": "Blocked"},
            cookies={"user_token": token_revoked, **csrf_cookies},
            headers={
                "Origin": "http://test",
                "Accept": "application/json",
                "X-CSRF-Token": csrf_token,
            },
        )
        assert res_create_api.status_code == 403
        assert res_create_api.json()["detail"] == "Hosting access revoked."


@pytest.mark.anyio
async def test_400_html_error_screen():
    """400 exceptions render unified error screen for HTML clients and JSON for API clients."""
    async with get_session() as session:
        admin = await create_user(
            session,
            email="admin_err@example.com",
            display_name="Admin",
            password_hash=hash_password("pw123"),
            is_admin=True,
        )
    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
    csrf_session_id = decode_token(admin_token)["jti"]
    csrf_token = generate_admin_csrf_token(str(csrf_session_id))
    csrf_cookies = {"admin_csrf": csrf_token}

    async with client() as http:
        # Browser client requesting text/html receives unified 400.html screen
        res_html = await http.post(
            "/admin/users/invite",
            data={"email": "admin_err@example.com", "csrf_token": csrf_token},
            cookies={"user_token": admin_token, **csrf_cookies},
            headers={"Origin": "http://test", "Accept": "text/html,application/xhtml+xml"},
        )
        assert res_html.status_code == 400
        assert "Bad Request" in res_html.text
        assert "400" in res_html.text
        assert "User is already an administrator." in res_html.text
        assert "Go Back" in res_html.text
        assert "/static/css/error.css" in res_html.text

        # API client receives JSON
        res_json = await http.post(
            "/admin/users/invite",
            data={"email": "admin_err@example.com", "csrf_token": csrf_token},
            cookies={"user_token": admin_token, **csrf_cookies},
            headers={"Origin": "http://test", "Accept": "application/json"},
        )
        assert res_json.status_code == 400
        assert res_json.json() == {"detail": "User is already an administrator."}


@pytest.mark.anyio
async def test_admin_users_table_layout_and_flash_alerts():
    """User table shows flash messages and keeps Hosting column clean without action buttons."""
    async with get_session() as session:
        admin = await create_user(
            session,
            email="admin_layout@example.com",
            display_name="Admin",
            password_hash=hash_password("pw123"),
            is_admin=True,
        )
        invited = await create_user(
            session,
            email="invited@example.com",
            display_name="Invited User",
            password_hash=None,
        )
        tok = await create_auth_token(
            session,
            user_id=invited.id,
            token_type="hosting_invite",
            expires_in_seconds=3600,
        )
    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)

    async with client() as http:
        # Success banner renders
        res = await http.get("/admin/users/?success=invite_sent", cookies={"user_token": admin_token})
        assert res.status_code == 200
        assert "Invitation sent successfully." in res.text
        assert "alert-success" in res.text

        # The list tags the pending invitation; resend and cancel live on the user page (#765)
        assert "Invitation pending</span>" in res.text
        detail = await http.get(f"/admin/users/{invited.id}/", cookies={"user_token": admin_token})
        assert f"/admin/users/invite/{tok.id}/resend" in detail.text
        assert f"/admin/users/invite/{tok.id}/cancel" in detail.text


@pytest.mark.anyio
async def test_hosting_access_email_uses_wrapping_class():
    email = f"{'longlocalpart' * 8}@example.org"
    async with get_session() as session:
        admin = await create_user(
            session,
            email="admin_wrapping@example.org",
            display_name="Admin",
            password_hash=hash_password("pw123"),
            is_admin=True,
        )
        await create_user(
            session,
            email=email,
            display_name="Long email",
            password_hash=hash_password("pw123"),
            can_host=True,
        )
    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)

    async with client() as http:
        response = await http.get("/admin/hosting-access/", cookies={"user_token": admin_token})

    assert response.status_code == 200
    assert f'<td class="ha-email-cell">{email}</td>' in response.text


@pytest.mark.anyio
async def test_demo_request_template_renders_from_the_notification_registry():
    """Demo requests use the same validated template registry as every other email."""
    from portal.notifications import _render, _source_for_default, get_definition

    definition = get_definition("demo_request")
    subject, body = _render(
        definition,
        definition.subject,
        _source_for_default(definition),
        {
            "email": "applicant@example.com", "firstName": "Jane", "lastName": "Doe",
            "companyName": "Tech Corp", "phoneNumber": "+1234567890", "country": "US",
            "industry": "Education", "companySize": "11-50", "languageSupport": "Live translation",
            "notes": "Looking forward to using VoxBento", "admin_url": "https://example.invalid/admin/users/42/",
        },
    )
    assert subject == "New VoxBento demo request"
    assert "Jane Doe" in body
    assert "applicant@example.com" in body
    assert "Tech Corp" in body
    assert "Open in Admin" in body


@pytest.mark.anyio
async def test_unverified_user_with_password_cannot_redeem_without_verification():
    """An unverified user with an existing password hash cannot redeem an invite without verifying their email first."""
    original_pw = "OriginalPassword123!"
    async with get_session() as session:
        user = await create_user(
            session,
            email="unverified_has_pw@example.com",
            display_name="Unverified User",
            password_hash=hash_password(original_pw),
            email_verified=False,
            can_host=False,
        )
        raw_token, tok = await create_hosting_invite(session, user.id, 3600)
        user_id = user.id

    async with client() as http:
        # GET should indicate user must verify email first
        resp_get = await http.get(f"/invite/accept/{raw_token}")
        assert resp_get.status_code == 200
        assert "verify your email address" in resp_get.text.lower()

        # POST without password fails
        resp_post_no_pw = await http.post(
            f"/invite/accept/{raw_token}",
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp_post_no_pw.status_code == 400
        assert "verify your email address" in resp_post_no_pw.text.lower()

        # POST with password also fails because email is unverified
        resp_post_pw = await http.post(
            f"/invite/accept/{raw_token}",
            data={"password": original_pw},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp_post_pw.status_code == 400
        assert "verify your email address" in resp_post_pw.text.lower()

        async with get_session() as session:
            updated = await get_user_by_id(session, user_id)
            assert updated.can_host is False
            assert updated.email_verified is False
            assert verify_password(original_pw, updated.password_hash) is True


@pytest.mark.anyio
async def test_verified_user_with_password_requires_authentication_or_password():
    """A verified user with an existing password hash must authenticate or supply password to redeem."""
    correct_pw = "ValidPassword123!"
    async with get_session() as session:
        user = await create_user(
            session,
            email="verified_has_pw@example.com",
            display_name="Verified User",
            password_hash=hash_password(correct_pw),
            email_verified=True,
            can_host=False,
        )
        raw_token, tok = await create_hosting_invite(session, user.id, 3600)
        user_id = user.id

    async with client() as http:
        # GET displays password verification form when unauthenticated
        resp_get = await http.get(f"/invite/accept/{raw_token}")
        assert resp_get.status_code == 200
        assert "Verify Password & Accept Invitation" in resp_get.text

        # POST without password when unauthenticated -> 400
        resp_post_no_pw = await http.post(
            f"/invite/accept/{raw_token}",
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp_post_no_pw.status_code == 400
        assert "invalid password" in resp_post_no_pw.text.lower()

        # POST with incorrect password -> 400
        resp_post_wrong = await http.post(
            f"/invite/accept/{raw_token}",
            data={"password": "WrongPassword999!"},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp_post_wrong.status_code == 400
        assert "invalid password" in resp_post_wrong.text.lower()

        # POST with correct password -> 303 redirect
        resp_post_ok = await http.post(
            f"/invite/accept/{raw_token}",
            data={"password": correct_pw},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp_post_ok.status_code == 303
        assert resp_post_ok.headers["location"] == "/workspace/"

        async with get_session() as session:
            updated = await get_user_by_id(session, user_id)
            assert updated.can_host is True
            assert updated.email_verified is True
            assert verify_password(correct_pw, updated.password_hash) is True
            assert updated.last_sign_in_at is not None

    # When already authenticated, accepts directly without password
    async with get_session() as session:
        user2 = await create_user(
            session,
            email="auth_user@example.com",
            display_name="Auth User",
            password_hash=hash_password("UserPassword123!"),
            email_verified=True,
            can_host=False,
        )
        raw_token2, tok2 = await create_hosting_invite(session, user2.id, 3600)
        user2_id = user2.id

    user2_cookie = create_user_token(user_id=user2_id, email="auth_user@example.com")
    async with client() as http:
        # GET shows direct accept button
        resp_get_auth = await http.get(f"/invite/accept/{raw_token2}", cookies={"user_token": user2_cookie})
        assert resp_get_auth.status_code == 200
        assert "Accept Invitation & Go to Workspace" in resp_get_auth.text

        # POST accepts without password
        resp_post_auth = await http.post(
            f"/invite/accept/{raw_token2}",
            cookies={"user_token": user2_cookie},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp_post_auth.status_code == 303
        assert resp_post_auth.headers["location"] == "/workspace/"

        async with get_session() as session:
            updated2 = await get_user_by_id(session, user2_id)
            assert updated2.can_host is True
            assert updated2.last_sign_in_at is None


@pytest.mark.anyio
async def test_signed_in_passwordless_user_can_accept_invite():
    """When a user without a password (e.g. stub or magic link) is already signed in, accepting the invite succeeds without requiring a password."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="passwordless_signed_in@example.com",
            display_name="Passwordless Signed In",
            password_hash=None,
            email_verified=False,
            can_host=False,
        )
        raw_token, tok = await create_hosting_invite(session, user.id, 3600)
        user_id = user.id

    cookie = create_user_token(user_id=user_id, email="passwordless_signed_in@example.com")
    async with client() as http:
        # GET shows accept button without password inputs
        resp_get = await http.get(f"/invite/accept/{raw_token}", cookies={"user_token": cookie})
        assert resp_get.status_code == 200
        assert "Accept Invitation & Go to Workspace" in resp_get.text

        # POST submits with empty/no password and succeeds
        resp_post = await http.post(
            f"/invite/accept/{raw_token}",
            cookies={"user_token": cookie},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert resp_post.status_code == 303
        assert resp_post.headers["location"] == "/workspace/"

        async with get_session() as session:
            updated = await get_user_by_id(session, user_id)
            assert updated.can_host is True


@pytest.mark.anyio
async def test_concurrent_redemption_atomicity(tmp_path):
    """Two concurrent redemption requests for the same token result in exactly one success and one 400."""
    db_file = tmp_path / "test_concurrent.db"
    await dispose()
    configure(f"sqlite+aiosqlite:///{db_file}")
    await init_db()
    try:
        async with get_session() as session:
            user = await create_user(
                session,
                email="concurrent_stub@example.com",
                display_name="Concurrent Stub",
                password_hash=None,
                email_verified=False,
                can_host=False,
            )
            raw_token, tok = await create_hosting_invite(session, user.id, 3600)
            user_id = user.id

        async with client() as http:
            req1 = http.post(
                f"/invite/accept/{raw_token}",
                data={"display_name": "Winner 1", "password": "Password123!", "password_confirm": "Password123!"},
                headers={"Origin": "http://test"},
                follow_redirects=False,
            )
            req2 = http.post(
                f"/invite/accept/{raw_token}",
                data={"display_name": "Winner 2", "password": "Password123!", "password_confirm": "Password123!"},
                headers={"Origin": "http://test"},
                follow_redirects=False,
            )
            res1, res2 = await asyncio.gather(req1, req2)

            status_codes = sorted([res1.status_code, res2.status_code])
            assert status_codes == [303, 400]

            err_res = res1 if res1.status_code == 400 else res2
            assert "invalid or expired invite token" in err_res.text.lower()

            async with get_session() as session:
                updated = await get_user_by_id(session, user_id)
                assert updated.can_host is True
                assert updated.password_hash is not None
                used_tok = await session.get(AuthToken, tok.id)
                assert used_tok.is_used is True
    finally:
        await dispose()
        configure("sqlite+aiosqlite://")
        await init_db()


@pytest.mark.anyio
async def test_anonymous_demo_request_does_not_mutate_existing_user_hosting_requested_at():
    """An unauthenticated request-demo matching an existing user's email does not mutate their hosting_requested_at flag (CWE-862)."""
    async with get_session() as session:
        target = await create_user(
            session,
            email="target_user@example.com",
            display_name="Target User",
            password_hash=hash_password("password123"),
            can_host=False,
        )
        target_id = target.id

    async with client() as http:
            res = await http.post(
                "/api/request-demo",
                json={
                    "firstName": "Spoofer",
                    "lastName": "User",
                    "email": "target_user@example.com",
                    "companyName": "Acme",
                    "notes": "Testing unauthorized bypass",
                },
            )
            assert res.status_code == 200
            assert res.json()["ok"] is True

            from portal.models import EmailDelivery
            async with get_session() as session:
                delivery = await session.scalar(select(EmailDelivery).order_by(EmailDelivery.id.desc()))
            assert delivery is not None
            assert delivery.notification_key == "demo_request"

            # DB flag must NOT have been updated
            async with get_session() as session:
                target_check = await get_user_by_id(session, target_id)
                assert target_check.hosting_requested_at is None


@pytest.mark.anyio
async def test_demo_modal_privacy_checkbox_starts_unchecked_and_is_required():
    """Verify the demo modal keeps its required consent and external assets."""
    from html.parser import HTMLParser
    from urllib.parse import urlsplit

    class DemoModalMarkupParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stylesheet_hrefs = []
            self.module_script_srcs = []
            self.privacy_checkbox_attributes = None

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            if tag.lower() == "link" and attributes.get("rel", "").lower() == "stylesheet":
                self.stylesheet_hrefs.append(attributes.get("href", ""))
            elif tag.lower() == "script" and attributes.get("type", "").lower() == "module":
                self.module_script_srcs.append(attributes.get("src", ""))
            elif tag.lower() == "input" and attributes.get("id") == "demo-privacy":
                self.privacy_checkbox_attributes = attributes

    async with client() as http:
        resp_home = await http.get("/")
        assert resp_home.status_code == 200

        parser = DemoModalMarkupParser()
        parser.feed(resp_home.text)

        assert any(
            urlsplit(href).path.endswith("/css/demo-modal.css")
            for href in parser.stylesheet_hrefs
        ), "demo-modal.css stylesheet link not found"
        assert any(
            urlsplit(src).path.endswith("/js/demo-modal.js")
            for src in parser.module_script_srcs
        ), "demo-modal.js module script not found"

        assert parser.privacy_checkbox_attributes is not None, "demo-privacy checkbox not found on home page"
        assert "required" in parser.privacy_checkbox_attributes, "demo-privacy checkbox must have required attribute"
        assert "checked" not in parser.privacy_checkbox_attributes, "demo-privacy checkbox must not start checked"


@pytest.mark.anyio
async def test_alembic_028_migration_with_pre_existing_memberships():
    """Verify migration 028 from a real pre-028 schema with existing memberships.

    Ensures event owners are backfilled with can_host=True while other users remain can_host=False.
    Also verifies clean downgrade to 027.
    """
    import importlib.util
    import tempfile
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    # Load 029 migration module
    mig_path = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "029_add_can_host_to_users.py"
    spec = importlib.util.spec_from_file_location("migration_029", mig_path)
    mig_029 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig_029)

    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)

    try:
        # 1. Create real pre-028 schema (027 state: users has NO can_host/hosting flags)
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email VARCHAR(255) NOT NULL UNIQUE,
                display_name VARCHAR(255),
                password_hash VARCHAR(255),
                email_verified BOOLEAN NOT NULL DEFAULT 0,
                is_admin BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME
            )
        """)
        cur.execute("""
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name VARCHAR(100),
                display_name VARCHAR(200) NOT NULL,
                slug VARCHAR(64) NOT NULL UNIQUE,
                created_at DATETIME
            )
        """)
        cur.execute("""
            CREATE TABLE event_memberships (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                event_id INTEGER NOT NULL,
                role VARCHAR(32) NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id),
                FOREIGN KEY (event_id) REFERENCES events(id)
            )
        """)

        # 2. Insert existing users, event, and memberships
        cur.execute("INSERT INTO users (id, email) VALUES (1, 'owner@example.com')")
        cur.execute("INSERT INTO users (id, email) VALUES (2, 'interpreter@example.com')")
        cur.execute("INSERT INTO users (id, email) VALUES (3, 'regular@example.com')")
        cur.execute(
            "INSERT INTO events (id, name, display_name, slug) VALUES (1, 'Test Event', 'Test Event', 'test-event')"
        )
        cur.execute("INSERT INTO event_memberships (user_id, event_id, role) VALUES (1, 1, 'event_owner')")
        cur.execute("INSERT INTO event_memberships (user_id, event_id, role) VALUES (2, 1, 'interpreter')")
        conn.commit()
        conn.close()

        # 3. Run migration 029 upgrade() using Alembic Operations on the SQLite connection
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.connect() as sa_conn:
            ctx = MigrationContext.configure(sa_conn)
            with Operations.context(ctx):
                mig_029.upgrade()
            sa_conn.commit()

        # 4. Verify post-upgrade schema and data
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        columns_post = [row[1] for row in cur.execute("PRAGMA table_info(users)").fetchall()]
        assert "can_host" in columns_post
        assert "hosting_requested_at" in columns_post
        assert "hosting_revoked_at" in columns_post

        # Verify backfill results: user 1 must have can_host=1, others can_host=0
        users_by_id = {row[0]: row[1] for row in cur.execute("SELECT id, can_host FROM users").fetchall()}
        assert users_by_id[1] == 1, "Event owner should have can_host=True"
        assert users_by_id[2] == 0, "Interpreter should have can_host=False"
        assert users_by_id[3] == 0, "Regular user should have can_host=False"
        conn.close()

        # 5. Run migration 029 downgrade()
        with engine.connect() as sa_conn:
            ctx = MigrationContext.configure(sa_conn)
            with Operations.context(ctx):
                mig_029.downgrade()
            sa_conn.commit()

        # 6. Verify columns are dropped cleanly
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        columns_downgrade = [row[1] for row in cur.execute("PRAGMA table_info(users)").fetchall()]
        assert "can_host" not in columns_downgrade
        assert "hosting_requested_at" not in columns_downgrade
        assert "hosting_revoked_at" not in columns_downgrade
        conn.close()
        engine.dispose()
    finally:
        if os.path.exists(db_path):
            os.unlink(db_path)


@pytest.mark.anyio
async def test_transient_db_lock_during_redemption_returns_503():
    """Transient SQLite lock conflict when token is not claimed returns 503 instead of 400."""
    from sqlalchemy.exc import OperationalError

    from portal.models import AuthToken

    async with get_session() as session:
        user = await create_user(
            session,
            email="transient_lock@example.com",
            display_name="Transient Lock User",
            password_hash=hash_password("Password123!"),
            email_verified=True,
            can_host=False,
        )
        raw_token, tok = await create_hosting_invite(session, user.id, 3600)
        tok_id = tok.id

    with patch(
        "sqlalchemy.ext.asyncio.AsyncSession.flush",
        side_effect=OperationalError("database is locked", None, Exception("database is locked")),
    ):
        async with client() as http:
            resp = await http.post(
                f"/invite/accept/{raw_token}",
                data={"password": "Password123!"},
                headers={"Origin": "http://test"},
                follow_redirects=False,
            )
            assert resp.status_code == 503
            assert "temporarily unavailable" in resp.text.lower() or "busy" in resp.text.lower()

    # Verify the token remains unused and can subsequently be redeemed successfully
    async with get_session() as session:
        token_after = await session.get(AuthToken, tok_id)
        assert token_after.is_used is False

    async with client() as http:
        retry_resp = await http.post(
            f"/invite/accept/{raw_token}",
            data={"password": "Password123!"},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert retry_resp.status_code == 303
        assert retry_resp.headers["location"] == "/workspace/"


@pytest.mark.anyio
async def test_get_access_flags_admin_has_all_flags():
    async with get_session() as session:
        admin = await create_user(
            session,
            email="flags_admin@example.com",
            display_name="Admin",
            password_hash=hash_password("pw123"),
            is_admin=True,
        )
        event = await create_event(session, slug="flags-admin-event", display_name="Admin Event")
        room = await create_room(session, event_id=event.id, display_name="Admin Room")

    token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
    req = create_mock_request(cookies={"user_token": token})

    flags = await get_access_flags(req, event_id=event.id, room_id=room.id)

    assert set(flags) == {
        "is_admin",
        "is_event_owner",
        "is_room_coordinator",
    }
    assert flags == {
        "is_admin": True,
        "is_event_owner": True,
        "is_room_coordinator": True,
    }


@pytest.mark.anyio
async def test_get_access_flags_event_owner_for_owned_event():
    async with get_session() as session:
        owner = await create_user(
            session,
            email="flags_owner@example.com",
            display_name="Owner",
            password_hash=hash_password("pw123"),
        )
        event = await create_event(session, slug="flags-owned-event", display_name="Owned Event")
        await set_event_membership(session, user_id=owner.id, event_id=event.id, role="event_owner")

    token = create_user_token(user_id=owner.id, email=owner.email)
    req = create_mock_request(cookies={"user_token": token})

    flags = await get_access_flags(req, event_id=event.id)

    assert flags == {
        "is_admin": False,
        "is_event_owner": True,
        "is_room_coordinator": True,
    }


@pytest.mark.anyio
async def test_get_access_flags_non_owner_cannot_access_unowned_event():
    async with get_session() as session:
        user = await create_user(
            session,
            email="flags_nonowner@example.com",
            display_name="Non-owner",
            password_hash=hash_password("pw123"),
        )
        event = await create_event(session, slug="flags-unowned-event", display_name="Unowned Event")

    token = create_user_token(user_id=user.id, email=user.email)
    req = create_mock_request(cookies={"user_token": token})

    flags = await get_access_flags(req, event_id=event.id)

    assert flags == {
        "is_admin": False,
        "is_event_owner": False,
        "is_room_coordinator": False,
    }


@pytest.mark.anyio
async def test_get_access_flags_coordinator_only_has_access_to_assigned_room():
    async with get_session() as session:
        user = await create_user(
            session,
            email="flags_coordinator@example.com",
            display_name="Coordinator",
            password_hash=hash_password("pw123"),
        )
        event = await create_event(session, slug="flags-coordinator-event", display_name="Coordinator Event")
        assigned_room = await create_room(session, event_id=event.id, display_name="Assigned Room")
        other_room = await create_room(session, event_id=event.id, display_name="Other Room")
        await set_room_membership(
            session,
            user_id=user.id,
            room_id=assigned_room.id,
            role="room_coordinator",
        )

    token = create_user_token(user_id=user.id, email=user.email)

    assigned_flags = await get_access_flags(
        create_mock_request(cookies={"user_token": token}),
        event_id=event.id,
        room_id=assigned_room.id,
    )
    other_flags = await get_access_flags(
        create_mock_request(cookies={"user_token": token}),
        event_id=event.id,
        room_id=other_room.id,
    )

    assert assigned_flags["is_room_coordinator"] is True
    assert assigned_flags["is_event_owner"] is False
    assert other_flags == {
        "is_admin": False,
        "is_event_owner": False,
        "is_room_coordinator": False,
    }


@pytest.mark.anyio
async def test_get_access_flags_rejects_room_from_different_event():
    """A coordinator must not gain access by combining mismatched event and room IDs."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="flags_cross_event@example.com",
            display_name="Cross-event Coordinator",
            password_hash=hash_password("pw123"),
        )
        event_a = await create_event(session, slug="flags-event-a", display_name="Event A")
        event_b = await create_event(session, slug="flags-event-b", display_name="Event B")
        room_b = await create_room(session, event_id=event_b.id, display_name="Room B")
        await set_room_membership(
            session,
            user_id=user.id,
            room_id=room_b.id,
            role="room_coordinator",
        )

    token = create_user_token(user_id=user.id, email=user.email)
    req = create_mock_request(cookies={"user_token": token})

    flags = await get_access_flags(req, event_id=event_a.id, room_id=room_b.id)

    assert flags == {
        "is_admin": False,
        "is_event_owner": False,
        "is_room_coordinator": False,
    }


@pytest.mark.anyio
async def test_get_access_flags_event_owner_without_room_membership():
    """Ownership comes from the room's parent event, not room membership."""
    async with get_session() as session:
        owner = await create_user(
            session,
            email="flags_owner_no_room_membership@example.com",
            display_name="Owner Without Room Membership",
            password_hash=hash_password("pw123"),
        )
        event = await create_event(session, slug="flags-owner-parent-event", display_name="Parent Event")
        room = await create_room(session, event_id=event.id, display_name="Owner's Room")
        await set_event_membership(session, user_id=owner.id, event_id=event.id, role="event_owner")

    token = create_user_token(user_id=owner.id, email=owner.email)
    req = create_mock_request(cookies={"user_token": token})

    flags = await get_access_flags(req, room_id=room.id)

    assert flags == {
        "is_admin": False,
        "is_event_owner": True,
        "is_room_coordinator": True,
    }


@pytest.mark.anyio
async def test_get_access_flags_unauthenticated_user_has_no_flags():
    req = create_mock_request()

    flags = await get_access_flags(req)

    assert flags == {
        "is_admin": False,
        "is_event_owner": False,
        "is_room_coordinator": False,
    }


@pytest.mark.anyio
async def test_get_access_flags_demoted_admin_stale_token():
    async with get_session() as session:
        user = await create_user(
            session,
            email="demoted@example.com",
            display_name="Demoted",
            is_admin=True,
        )
        user_id, email = user.id, user.email

    token = create_user_token(user_id=user_id, email=email, is_admin=True)
    async with get_session() as session:
        await update_user(session, user_id, is_admin=False)

    flags = await get_access_flags(create_mock_request(cookies={"user_token": token}))
    assert flags == {
        "is_admin": False,
        "is_event_owner": False,
        "is_room_coordinator": False,
    }


@pytest.mark.anyio
async def test_get_access_flags_deactivated_user_stale_token():
    async with get_session() as session:
        user = await create_user(
            session,
            email="inactive@example.com",
            display_name="Inactive",
        )
        user_id, email = user.id, user.email

    token = create_user_token(user_id=user_id, email=email)
    async with get_session() as session:
        await update_user_active(session, user_id, is_active=False)

    flags = await get_access_flags(create_mock_request(cookies={"user_token": token}))
    assert flags == {
        "is_admin": False,
        "is_event_owner": False,
        "is_room_coordinator": False,
    }


@pytest.mark.anyio
async def test_get_access_flags_deleted_user_stale_token():
    async with get_session() as session:
        user = await create_user(
            session,
            email="deleted@example.com",
            display_name="Deleted",
            is_admin=True,
        )
        user_id, email = user.id, user.email

    token = create_user_token(user_id=user_id, email=email, is_admin=True)
    async with get_session() as session:
        assert await delete_user(session, user_id) is True

    flags = await get_access_flags(create_mock_request(cookies={"user_token": token}))
    assert flags == {
        "is_admin": False,
        "is_event_owner": False,
        "is_room_coordinator": False,
    }


@pytest.mark.anyio
async def test_get_access_flags_legacy_admin_token_alone_grants_no_flags():
    async with get_session() as session:
        user = await create_user(
            session,
            email="legacy-admin@example.com",
            display_name="Legacy Admin",
            is_admin=True,
        )

    token = create_user_token(
        user_id=user.id,
        email=user.email,
        is_admin=True,
    )
    flags = await get_access_flags(create_mock_request(cookies={"admin_token": token}))
    assert flags == {
        "is_admin": False,
        "is_event_owner": False,
        "is_room_coordinator": False,
    }


@pytest.mark.anyio
async def test_get_access_flags_event_owner_without_context():
    async with get_session() as session:
        user = await create_user(
            session,
            email="flags_owner_no_context@example.com",
            display_name="Event Owner",
            password_hash=hash_password("pw123"),
        )
        event = await create_event(session, slug="flags-owner-no-context", display_name="Owned Event")
        await set_event_membership(session, user_id=user.id, event_id=event.id, role="event_owner")

    token = create_user_token(user_id=user.id, email=user.email)
    flags = await get_access_flags(create_mock_request(cookies={"user_token": token}))

    assert flags == {
        "is_admin": False,
        "is_event_owner": True,
        "is_room_coordinator": True,
    }


@pytest.mark.anyio
async def test_get_access_flags_host_without_context():
    async with get_session() as session:
        user = await create_user(
            session,
            email="flags_host_no_context@example.com",
            display_name="Host",
            password_hash=hash_password("pw123"),
            can_host=True,
        )

    token = create_user_token(user_id=user.id, email=user.email)
    flags = await get_access_flags(create_mock_request(cookies={"user_token": token}))

    assert flags == {
        "is_admin": False,
        "is_event_owner": True,
        "is_room_coordinator": True,
    }


@pytest.mark.anyio
async def test_invite_acceptance_user_cookie_is_secure_over_forwarded_https():
    async with get_session() as session:
        user = await create_user(
            session,
            email="secure-cookie@example.com",
            display_name="Cookie Stub",
            password_hash=None,
            email_verified=False,
            can_host=False,
        )
        raw_token, _ = await create_hosting_invite(session, user.id, 3600)

    async with client() as http:
        resp = await http.post(
            f"/invite/accept/{raw_token}",
            data={
                "display_name": "Cookie Organizer",
                "password": "ValidPassword123!",
                "password_confirm": "ValidPassword123!",
            },
            headers={"Origin": "http://test", "x-forwarded-proto": "https"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    cookie = next(v for k, v in resp.headers.multi_items() if k == "set-cookie" and v.startswith("user_token="))
    assert "Secure" in cookie
    assert "HttpOnly" in cookie


@pytest.mark.anyio
async def test_get_access_flags_admin_keeps_flags_for_unknown_or_mismatched_room():
    """An Admin's navigation must not disappear because the page names a room that is not there."""
    async with get_session() as session:
        admin = await create_user(
            session,
            email="flags_admin_bad_room@example.com",
            display_name="Admin",
            password_hash=hash_password("pw123"),
            is_admin=True,
        )
        event_a = await create_event(session, slug="flags-admin-bad-room-a", display_name="Event A")
        event_b = await create_event(session, slug="flags-admin-bad-room-b", display_name="Event B")
        room_b = await create_room(session, event_id=event_b.id, display_name="Room B")

    token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
    all_flags = {"is_admin": True, "is_event_owner": True, "is_room_coordinator": True}

    missing = await get_access_flags(create_mock_request(cookies={"user_token": token}), room_id=999_999)
    mismatched = await get_access_flags(
        create_mock_request(cookies={"user_token": token}), event_id=event_a.id, room_id=room_b.id
    )

    assert missing == all_flags
    assert mismatched == all_flags


@pytest.mark.anyio
async def test_get_access_flags_whole_event_coordinator_covers_each_room():
    """A coordinator given for the whole event coordinates its rooms, with or without event_id in the call."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="flags_event_coordinator@example.com",
            display_name="Event Coordinator",
            password_hash=hash_password("pw123"),
        )
        event = await create_event(session, slug="flags-event-coordinator", display_name="Event")
        other_event = await create_event(session, slug="flags-event-coordinator-other", display_name="Other")
        room = await create_room(session, event_id=event.id, display_name="Room")
        other_room = await create_room(session, event_id=other_event.id, display_name="Other Room")
        await set_event_membership(session, user_id=user.id, event_id=event.id, role="room_coordinator")

    token = create_user_token(user_id=user.id, email=user.email)
    coordinator_only = {"is_admin": False, "is_event_owner": False, "is_room_coordinator": True}
    none = {"is_admin": False, "is_event_owner": False, "is_room_coordinator": False}

    def req():
        return create_mock_request(cookies={"user_token": token})

    assert await get_access_flags(req(), room_id=room.id) == coordinator_only
    assert await get_access_flags(req(), event_id=event.id, room_id=room.id) == coordinator_only
    assert await get_access_flags(req(), event_id=event.id) == coordinator_only
    assert await get_access_flags(req()) == coordinator_only
    assert await get_access_flags(req(), room_id=other_room.id) == none
    assert await get_access_flags(req(), event_id=other_event.id) == none


@pytest.mark.anyio
async def test_get_access_flags_room_coordinator_on_event_page():
    """A coordinator of one room keeps the coordinator flag on that event's pages, and only that event's."""
    async with get_session() as session:
        user = await create_user(
            session,
            email="flags_room_coordinator_event@example.com",
            display_name="Room Coordinator",
            password_hash=hash_password("pw123"),
        )
        event = await create_event(session, slug="flags-room-coordinator-event", display_name="Event")
        other_event = await create_event(session, slug="flags-room-coordinator-other", display_name="Other")
        room = await create_room(session, event_id=event.id, display_name="Room")
        await set_room_membership(session, user_id=user.id, room_id=room.id, role="room_coordinator")

    token = create_user_token(user_id=user.id, email=user.email)

    own = await get_access_flags(create_mock_request(cookies={"user_token": token}), event_id=event.id)
    other = await get_access_flags(create_mock_request(cookies={"user_token": token}), event_id=other_event.id)

    assert own == {"is_admin": False, "is_event_owner": False, "is_room_coordinator": True}
    assert other == {"is_admin": False, "is_event_owner": False, "is_room_coordinator": False}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name", ["x" * 201, "bell\x07name", "c1\x85name", "\x85Organizer", "\t", " \x07 "]
)
async def test_admin_invite_rejects_invalid_display_name(name):
    async with get_session() as session:
        admin = await create_user(session, email="admin@example.com", display_name="Admin", is_admin=True)

    admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
    csrf = generate_admin_csrf_token(str(decode_token(admin_token)["jti"]))
    async with client() as http:
        res = await http.post(
            "/admin/users/invite",
            data={"email": "new.host@example.com", "display_name": name, "csrf_token": csrf},
            cookies={"user_token": admin_token, "admin_csrf": csrf},
            headers={"Origin": "http://test"},
        )
    assert res.status_code == 400
    assert "without control characters" in res.text
    async with get_session() as session:
        assert (await session.execute(select(User).where(User.email == "new.host@example.com"))).scalar_one_or_none() is None


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["x" * 201, "bell\x07name", "\t", " \x07 "])
async def test_invite_acceptance_rejects_invalid_display_name(name):
    async with get_session() as session:
        user = await create_user(
            session, email="invited@example.com", display_name="Invited Stub", password_hash=None, email_verified=False
        )
        raw_token, _ = await create_hosting_invite(session, user.id, 3600)

    form = {"password": "ValidPassword123!", "password_confirm": "ValidPassword123!"}
    async with client() as http:
        bad = await http.post(
            f"/invite/accept/{raw_token}",
            data={**form, "display_name": name},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert bad.status_code == 400
        assert "without control characters" in bad.text
        async with get_session() as session:
            stub = await get_user_by_id(session, user.id)
            assert stub.display_name == "Invited Stub"
            assert stub.password_hash is None

        ok = await http.post(
            f"/invite/accept/{raw_token}",
            data={**form, "display_name": "  New   Organizer "},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
        assert ok.status_code == 303
    async with get_session() as session:
        assert (await get_user_by_id(session, user.id)).display_name == "New Organizer"


@pytest.mark.anyio
async def test_request_demo_button_visibility_starts_at_tablet_breakpoint():
    async with client() as http:
        response = await http.get('/')

    assert response.status_code == 200, response.text
    button = next(line for line in response.text.splitlines() if 'data-demo-modal-open' in line)
    classes = button.split('class="', 1)[1].split('"', 1)[0].split()
    assert '!hidden' in classes
    assert 'md:!inline-flex' in classes
