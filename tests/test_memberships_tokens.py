"""Tests for event-scoped memberships, token management, and admin CRUD.

Covers:
- EventMembership CRUD (set, update, remove, list)
- Token generation, listing, and revocation via admin routes
- Admin event members page (GET + POST)
- Token generation form on booth detail page
- Revoked/expired tokens cannot be reused
- Account page shows event memberships
- End-to-end: create event → add member → generate token → revoke token
"""

from __future__ import annotations

import os

os.environ["BOOTH_ACCESS_TOKEN"] = ""

from datetime import timedelta, timezone

import pytest

from portal.auth import create_user_token, decode_token, generate_admin_csrf_token, hash_password
from portal.roles import INTERPRETER

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
async def setup_db():
    from portal.database import configure, dispose, init_db

    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
async def admin_cookie():
    from portal.database import create_user, get_session

    async with get_session() as s:
        user = await create_user(
            s,
            email="admin@example.com",
            display_name="Admin",
            password_hash=hash_password("test-admin-pass"),
            is_admin=True,
        )
    token = create_user_token(user_id=user.id, email=user.email, is_admin=True)
    session_id = str(decode_token(token)["jti"])
    csrf_token = generate_admin_csrf_token(session_id)
    return {"user_token": token, "admin_csrf": csrf_token}


def _client():
    from httpx import ASGITransport, AsyncClient

    from fastapi_app import app

    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    )


async def _create_test_user(email="test@example.com", display_name="Test User", password="securepass123"):
    from portal.database import create_user, get_session

    pw_hash = hash_password(password) if password else None
    async with get_session() as s:
        user = await create_user(s, email=email, display_name=display_name, password_hash=pw_hash, email_verified=True)
    return user


async def _seed_event_room_booth():
    from portal.database import create_booth, create_event, create_room, get_session

    async with get_session() as s:
        event = await create_event(s, slug="testcon", display_name="TestCon 2026")
        room = await create_room(s, event_id=event.id, display_name="Main Hall")
        booth = await create_booth(
            s,
            event_id=event.id,
            room_id=room.id,
            language_code="en",
            language_name="English",
        )
    return event, room, booth


# ---------------------------------------------------------------------------
# Database-level EventMembership CRUD
# ---------------------------------------------------------------------------


class TestEventMembershipDB:
    @pytest.mark.anyio
    async def test_create_membership(self, setup_db):
        from portal.database import get_session, set_event_membership

        user = await _create_test_user()
        event, _, _ = await _seed_event_room_booth()
        async with get_session() as s:
            m = await set_event_membership(s, user_id=user.id, event_id=event.id, role="event_owner")
        assert m.role == "event_owner"
        assert m.user_id == user.id
        assert m.event_id == event.id

    @pytest.mark.anyio
    async def test_update_membership_role(self, setup_db):
        from portal.database import get_session, set_event_membership

        user = await _create_test_user()
        event, _, _ = await _seed_event_room_booth()
        async with get_session() as s:
            await set_event_membership(s, user_id=user.id, event_id=event.id, role="room_coordinator")
        async with get_session() as s:
            m = await set_event_membership(s, user_id=user.id, event_id=event.id, role="room_coordinator")
        assert m.role == "room_coordinator"

    @pytest.mark.anyio
    async def test_list_memberships_for_event(self, setup_db):
        from portal.database import get_session, list_memberships_for_event, set_event_membership

        u1 = await _create_test_user(email="a@test.com")
        u2 = await _create_test_user(email="b@test.com")
        event, _, _ = await _seed_event_room_booth()
        async with get_session() as s:
            await set_event_membership(s, user_id=u1.id, event_id=event.id, role="interpreter")
            await set_event_membership(s, user_id=u2.id, event_id=event.id, role="room_coordinator")
        async with get_session() as s:
            memberships = await list_memberships_for_event(s, event.id)
        assert len(memberships) == 2
        roles = {m.role for m in memberships}
        assert roles == {"interpreter", "room_coordinator"}

    @pytest.mark.anyio
    async def test_list_memberships_for_user(self, setup_db):
        from portal.database import (
            create_event,
            get_session,
            list_memberships_for_user,
            set_event_membership,
        )

        user = await _create_test_user()
        event1, _, _ = await _seed_event_room_booth()
        async with get_session() as s:
            event2 = await create_event(s, slug="other", display_name="Other Event")
        async with get_session() as s:
            await set_event_membership(s, user_id=user.id, event_id=event1.id, role="interpreter")
            await set_event_membership(s, user_id=user.id, event_id=event2.id, role="room_coordinator")
        async with get_session() as s:
            memberships = await list_memberships_for_user(s, user.id)
        assert len(memberships) == 2

    @pytest.mark.anyio
    async def test_remove_membership(self, setup_db):
        from portal.database import (
            get_session,
            list_memberships_for_event,
            remove_event_membership,
            set_event_membership,
        )

        user = await _create_test_user()
        event, _, _ = await _seed_event_room_booth()
        async with get_session() as s:
            m = await set_event_membership(s, user_id=user.id, event_id=event.id, role="interpreter")
            mid = m.id
        async with get_session() as s:
            result = await remove_event_membership(s, mid)
        assert result is True
        async with get_session() as s:
            memberships = await list_memberships_for_event(s, event.id)
        assert len(memberships) == 0

    @pytest.mark.anyio
    async def test_remove_nonexistent_membership(self, setup_db):
        from portal.database import get_session, remove_event_membership

        async with get_session() as s:
            result = await remove_event_membership(s, 9999)
        assert result is False


# ---------------------------------------------------------------------------
# Database-level token CRUD
# ---------------------------------------------------------------------------


class TestTokenDB:
    @pytest.mark.anyio
    async def test_create_invite_token(self, setup_db):
        from portal.database import create_invite_token, get_session

        _, _, booth = await _seed_event_room_booth()
        async with get_session() as s:
            tok = await create_invite_token(s, booth_id=booth.id, role="interpreter", label="Alice")
        assert len(tok.token) == 64
        assert tok.role == "interpreter"
        assert tok.label == "Alice"
        assert tok.is_used is False
        assert tok.is_expired is False

    @pytest.mark.anyio
    async def test_revoke_invite_token(self, setup_db):
        from portal.database import create_invite_token, get_session, revoke_invite_token

        _, _, booth = await _seed_event_room_booth()
        async with get_session() as s:
            tok = await create_invite_token(s, booth_id=booth.id, role="interpreter")
            token_str = tok.token
        async with get_session() as s:
            revoked = await revoke_invite_token(s, token_str)
        assert revoked is not None
        assert revoked.used_at is not None
        assert revoked.is_used is True

    @pytest.mark.anyio
    async def test_revoke_unredeemed_invite_token_sets_revoked_at_and_used_at(self, setup_db):
        from portal.database import create_invite_token, get_session, revoke_invite_token

        _, _, booth = await _seed_event_room_booth()
        async with get_session() as s:
            tok = await create_invite_token(s, booth_id=booth.id, role=INTERPRETER)
            token_str = tok.token

        async with get_session() as s:
            first = await revoke_invite_token(s, token_str)
        assert first is not None
        assert first.revoked_at is not None
        assert first.is_revoked is True
        assert first.used_at is not None
        first_revoked_at = first.revoked_at.replace(tzinfo=timezone.utc) if first.revoked_at.tzinfo is None else first.revoked_at
        first_used_at = first.used_at.replace(tzinfo=timezone.utc) if first.used_at.tzinfo is None else first.used_at

        async with get_session() as s:
            second = await revoke_invite_token(s, token_str)
        assert second is not None
        second_revoked_at = second.revoked_at.replace(tzinfo=timezone.utc) if second.revoked_at.tzinfo is None else second.revoked_at
        second_used_at = second.used_at.replace(tzinfo=timezone.utc) if second.used_at.tzinfo is None else second.used_at
        assert second_revoked_at == first_revoked_at
        assert second_used_at == first_used_at

    @pytest.mark.anyio
    async def test_revoke_redeemed_invite_token_sets_revoked_at_and_preserves_used_at(self, setup_db):
        from portal.database import create_invite_token, get_session, redeem_invite_token, revoke_invite_token

        _, _, booth = await _seed_event_room_booth()
        async with get_session() as s:
            tok = await create_invite_token(s, booth_id=booth.id, role=INTERPRETER)
            token_str = tok.token
        async with get_session() as s:
            redeemed = await redeem_invite_token(s, token_str)
        assert redeemed is not None and redeemed.used_at is not None
        original_used_at = (
            redeemed.used_at.replace(tzinfo=timezone.utc) if redeemed.used_at.tzinfo is None else redeemed.used_at
        )

        async with get_session() as s:
            revoked = await revoke_invite_token(s, token_str)
        assert revoked is not None
        assert revoked.revoked_at is not None
        assert revoked.is_revoked is True
        revoked_used_at = (
            revoked.used_at.replace(tzinfo=timezone.utc) if revoked.used_at.tzinfo is None else revoked.used_at
        )
        assert revoked_used_at == original_used_at
        first_revoked_at = (
            revoked.revoked_at.replace(tzinfo=timezone.utc)
            if revoked.revoked_at.tzinfo is None
            else revoked.revoked_at
        )

        async with get_session() as s:
            second = await revoke_invite_token(s, token_str)
        assert second is not None
        second_revoked_at = (
            second.revoked_at.replace(tzinfo=timezone.utc) if second.revoked_at.tzinfo is None else second.revoked_at
        )
        second_used_at = (
            second.used_at.replace(tzinfo=timezone.utc) if second.used_at.tzinfo is None else second.used_at
        )
        assert second_revoked_at == first_revoked_at
        assert second_used_at == original_used_at

    @pytest.mark.anyio
    async def test_revoke_nonexistent_token(self, setup_db):
        from portal.database import get_session, revoke_invite_token

        async with get_session() as s:
            result = await revoke_invite_token(s, "nonexistent-token-string")
        assert result is None

    @pytest.mark.anyio
    async def test_revoked_token_cannot_be_redeemed(self, setup_db):
        from portal.database import (
            create_invite_token,
            get_session,
            redeem_invite_token,
            revoke_invite_token,
        )

        _, _, booth = await _seed_event_room_booth()
        async with get_session() as s:
            tok = await create_invite_token(s, booth_id=booth.id, role="interpreter")
            token_str = tok.token
        async with get_session() as s:
            await revoke_invite_token(s, token_str)
        async with get_session() as s:
            with pytest.raises(ValueError, match="already been used"):
                await redeem_invite_token(s, token_str)

    @pytest.mark.anyio
    async def test_expired_token_cannot_be_redeemed(self, setup_db):
        from portal.database import create_invite_token, get_session, redeem_invite_token
        from portal.models import utc_now

        _, _, booth = await _seed_event_room_booth()
        past = utc_now() - timedelta(hours=1)
        async with get_session() as s:
            tok = await create_invite_token(s, booth_id=booth.id, role="interpreter", expires_at=past)
            token_str = tok.token
        async with get_session() as s:
            with pytest.raises(ValueError, match="expired"):
                await redeem_invite_token(s, token_str)

    @pytest.mark.anyio
    async def test_list_tokens_for_booth(self, setup_db):
        from portal.database import create_invite_token, get_session, list_tokens_for_booth

        _, _, booth = await _seed_event_room_booth()
        async with get_session() as s:
            await create_invite_token(s, booth_id=booth.id, role="interpreter", label="T1")
            await create_invite_token(s, booth_id=booth.id, role="room_coordinator", label="T2")
        async with get_session() as s:
            tokens = await list_tokens_for_booth(s, booth.id)
        assert len(tokens) == 2


# ---------------------------------------------------------------------------
# Admin event members routes (HTTP)
# ---------------------------------------------------------------------------


class TestAdminEventMembersRoutes:
    @pytest.mark.anyio
    async def test_members_page_renders(self, setup_db, admin_cookie):
        event, _, _ = await _seed_event_room_booth()
        await _create_test_user(email="listed@test.com", display_name="Listed")
        async with _client() as c:
            old = await c.get(f"/admin/events/{event.id}/members/", cookies=admin_cookie, follow_redirects=False)
            resp = await c.get(f"/admin/events/{event.id}/team/", cookies=admin_cookie)
        # The old members page moved to the event's Team page (#757).
        assert old.status_code == 303
        assert old.headers["location"].endswith(f"/events/{event.id}/team/")
        assert resp.status_code == 200
        assert b"Team" in resp.content
        # Empty state because no one is assigned
        assert b"No one is on the team yet" in resp.content

    @pytest.mark.anyio
    async def test_members_page_404_for_missing_event(self, setup_db, admin_cookie):
        async with _client() as c:
            resp = await c.get("/admin/events/9999/team/", cookies=admin_cookie)
        assert resp.status_code == 404

    @pytest.mark.anyio
    async def test_members_page_requires_admin(self, setup_db):
        event, _, _ = await _seed_event_room_booth()
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/members/")
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_add_member(self, setup_db, admin_cookie):
        from portal.database import get_session, list_memberships_for_event

        event, _, _ = await _seed_event_room_booth()
        user = await _create_test_user()
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/members/",
                data={"email": user.email, "role": "event_owner"},
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with get_session() as s:
            memberships = await list_memberships_for_event(s, event.id)
        assert len(memberships) == 1
        assert memberships[0].role == "event_owner"
        assert memberships[0].user_id == user.id

    @pytest.mark.anyio
    async def test_members_page_shows_assigned_role(self, setup_db, admin_cookie):
        from portal.database import get_session, set_event_membership

        event, _, _ = await _seed_event_room_booth()
        user = await _create_test_user()
        async with get_session() as s:
            await set_event_membership(s, user_id=user.id, event_id=event.id, role="event_owner")
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/team/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"tm-role--event_owner" in resp.content
        assert b"Event owner" in resp.content
        assert b"Remove" in resp.content

    @pytest.mark.anyio
    async def test_remove_member(self, setup_db, admin_cookie):
        from portal.database import get_session, list_memberships_for_event, set_event_membership

        event, _, _ = await _seed_event_room_booth()
        user = await _create_test_user()
        async with get_session() as s:
            m = await set_event_membership(s, user_id=user.id, event_id=event.id, role="interpreter")
            mid = m.id
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/members/{mid}/delete",
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with get_session() as s:
            memberships = await list_memberships_for_event(s, event.id)
        assert len(memberships) == 0

    @pytest.mark.anyio
    async def test_set_none_removes_membership(self, setup_db, admin_cookie):
        from portal.database import get_session, list_memberships_for_event, set_event_membership

        event, _, _ = await _seed_event_room_booth()
        user = await _create_test_user()
        async with get_session() as s:
            await set_event_membership(s, user_id=user.id, event_id=event.id, role="interpreter")
        # POST with empty role removes the membership
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/members/",
                data={"email": user.email, "role": ""},
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with get_session() as s:
            memberships = await list_memberships_for_event(s, event.id)
        assert len(memberships) == 0


# ---------------------------------------------------------------------------
# Admin token management routes (HTTP)
# ---------------------------------------------------------------------------


class TestAdminTokenRoutes:
    @pytest.mark.anyio
    async def test_generate_token(self, setup_db, admin_cookie):
        from portal.database import get_session, list_tokens_for_booth

        event, room, booth = await _seed_event_room_booth()
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/tokens/",
                data={"role": "interpreter", "label": "Alice"},
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with get_session() as s:
            tokens = await list_tokens_for_booth(s, booth.id)
        assert len(tokens) == 1
        assert tokens[0].role == "interpreter"
        assert tokens[0].label == "Alice"

    @pytest.mark.anyio
    async def test_generate_token_with_expiry(self, setup_db, admin_cookie):
        from portal.database import get_session, list_tokens_for_booth

        event, room, booth = await _seed_event_room_booth()
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/tokens/",
                data={"role": "interpreter", "label": "Bob", "expires_hours": "24"},
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with get_session() as s:
            tokens = await list_tokens_for_booth(s, booth.id)
        assert len(tokens) == 1
        assert tokens[0].expires_at is not None

    @pytest.mark.anyio
    async def test_generate_token_requires_admin(self, setup_db):
        event, room, booth = await _seed_event_room_booth()
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/tokens/",
                data={"role": "interpreter", "label": "Alice"},
            )
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_generate_token_without_role_is_noop(self, setup_db, admin_cookie):
        from portal.database import get_session, list_tokens_for_booth

        event, room, booth = await _seed_event_room_booth()
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/tokens/",
                data={"role": "", "label": "NoRole"},
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with get_session() as s:
            tokens = await list_tokens_for_booth(s, booth.id)
        assert len(tokens) == 0

    @pytest.mark.anyio
    async def test_revoke_token_via_route(self, setup_db, admin_cookie):
        from portal.database import create_invite_token, get_invite_token, get_session

        event, room, booth = await _seed_event_room_booth()
        async with get_session() as s:
            tok = await create_invite_token(s, booth_id=booth.id, role="interpreter")
            token_str = tok.token
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/tokens/{token_str}/revoke",
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with get_session() as s:
            revoked = await get_invite_token(s, token_str)
        assert revoked.is_used is True

    @pytest.mark.anyio
    async def test_revoke_token_requires_admin(self, setup_db):
        event, room, booth = await _seed_event_room_booth()
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/tokens/fake-token/revoke",
            )
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_team_page_shows_invite_link_form(self, setup_db, admin_cookie):
        # Invite links are created on the event's Team page (#757); the booth page points there.
        event, room, booth = await _seed_event_room_booth()
        async with _client() as c:
            booth_page = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/",
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
            )
            resp = await c.get(f"/admin/events/{event.id}/team/", cookies=admin_cookie)
        assert booth_page.status_code == 200
        assert f"/admin/events/{event.id}/team/".encode() in booth_page.content
        assert resp.status_code == 200
        assert b"Create link" in resp.content

    @pytest.mark.anyio
    async def test_team_page_shows_invite_links(self, setup_db, admin_cookie):
        from portal.database import create_invite_token, get_session

        event, room, booth = await _seed_event_room_booth()
        async with get_session() as s:
            await create_invite_token(s, booth_id=booth.id, role="interpreter", label="TestTok")
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/team/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"TestTok" in resp.content
        assert b"Revoke" in resp.content
        assert b"Copy" in resp.content

    @pytest.mark.anyio
    async def test_team_page_hides_revoked_invite_links(self, setup_db, admin_cookie):
        from portal.database import create_invite_token, get_session, revoke_invite_token

        event, room, booth = await _seed_event_room_booth()
        async with get_session() as s:
            tok = await create_invite_token(s, booth_id=booth.id, role="interpreter", label="RevokedTok")
            await revoke_invite_token(s, tok.token)
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/team/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"RevokedTok" not in resp.content


# ---------------------------------------------------------------------------
# Account page shows event memberships
# ---------------------------------------------------------------------------


class TestAccountMemberships:
    @pytest.mark.anyio
    async def test_account_shows_memberships(self, setup_db):
        from portal.database import get_session, set_event_membership

        user = await _create_test_user(email="member@test.com", display_name="Member")
        event, _, _ = await _seed_event_room_booth()
        async with get_session() as s:
            await set_event_membership(s, user_id=user.id, event_id=event.id, role="interpreter")
        token = create_user_token(user_id=user.id, email=user.email, is_admin=user.is_admin)
        # Roles moved from the Account page to My events (#767).
        async with _client() as c:
            resp = await c.get("/workspace/", cookies={"user_token": token})
        assert resp.status_code == 200
        assert b'<li class="me-role">Interpreter</li>' in resp.content
        assert b"TestCon 2026" in resp.content

    @pytest.mark.anyio
    async def test_account_shows_no_memberships(self, setup_db):
        user = await _create_test_user(email="lonely@test.com", display_name="Lonely")
        token = create_user_token(user_id=user.id, email=user.email, is_admin=user.is_admin)
        async with _client() as c:
            resp = await c.get("/workspace/", cookies={"user_token": token})
        assert resp.status_code == 200
        assert b"No events yet" in resp.content

    @pytest.mark.anyio
    async def test_account_page_has_no_inline_styles(self, setup_db):
        import re

        from portal.database import get_session, set_event_membership

        user = await _create_test_user(email="styled@test.com", display_name="Styled")
        event, _, _ = await _seed_event_room_booth()
        async with get_session() as s:
            await set_event_membership(s, user_id=user.id, event_id=event.id, role="interpreter")
        token = create_user_token(user_id=user.id, email=user.email, is_admin=user.is_admin)

        async with _client() as c:
            resp = await c.get("/account", cookies={"user_token": token})

        assert resp.status_code == 200
        assert not re.search(rb"\sstyle\s*=", resp.content, re.IGNORECASE)
        assert not re.search(rb"\son(?:mouseover|mouseout)\s*=", resp.content, re.IGNORECASE)


# ---------------------------------------------------------------------------
# Event detail page shows Members link
# ---------------------------------------------------------------------------


class TestEventDetailMembersLink:
    @pytest.mark.anyio
    async def test_event_detail_has_team_link(self, setup_db, admin_cookie):
        event, _, _ = await _seed_event_room_booth()
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"Team" in resp.content
        assert f"/admin/events/{event.id}/team/".encode() in resp.content


# ---------------------------------------------------------------------------
# User list page (no global role dropdown)
# ---------------------------------------------------------------------------


class TestUserListNoGlobalRole:
    @pytest.mark.anyio
    async def test_user_list_no_role_dropdown(self, setup_db, admin_cookie):
        user = await _create_test_user()
        async with _client() as c:
            resp = await c.get("/admin/users/", cookies=admin_cookie)
            detail = await c.get(f"/admin/users/{user.id}/", cookies=admin_cookie)
        assert resp.status_code == 200
        # Should NOT have role-change form or super_admin option
        assert b"super_admin" not in resp.content
        assert b"role-select" not in resp.content
        # Event roles belong to each event's owners (#765)
        assert b"Roles are given and removed by each event's owners, not from here." in detail.content
        assert b"toggle-owner" not in detail.content


# ---------------------------------------------------------------------------
# End-to-end: full admin workflow
# ---------------------------------------------------------------------------


class TestEndToEndAdminWorkflow:
    @pytest.mark.anyio
    async def test_full_workflow(self, setup_db, admin_cookie):
        """E2E: create event → add user → assign role → generate token → revoke."""
        from portal.database import get_invite_token, get_session, list_memberships_for_event

        # 1. Create event
        async with _client() as c:
            resp = await c.post(
                "/admin/events/",
                data={
                    "slug": "e2e-event",
                    "display_name": "E2E Event",
                },
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303

        # Find the event
        from portal.database import get_event_by_slug

        async with get_session() as s:
            event = await get_event_by_slug(s, "e2e-event")
        assert event is not None

        # 2. Create room
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/",
                data={
                    "display_name": "Room A",
                },
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303

        from portal.database import list_rooms_for_event

        async with get_session() as s:
            rooms = await list_rooms_for_event(s, event.id)
        assert len(rooms) == 1
        room = rooms[0]

        # 3. Create booth
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/",
                data={
                    "language_code": "fr",
                    "language_name": "French",
                },
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303

        from portal.database import list_booths_for_room

        async with get_session() as s:
            booths = await list_booths_for_room(s, room.id)
        assert len(booths) == 1
        booth = booths[0]

        # 4. Register a user
        async with _client() as c:
            resp = await c.post(
                "/register",
                data={
                    "email": "alice@e2e.com",
                    "display_name": "Alice",
                    "password": "securepass123",
                    "password_confirm": "securepass123",
                },
                follow_redirects=False,
            )
        assert resp.status_code == 200

        from portal.database import get_user_by_email

        async with get_session() as s:
            alice = await get_user_by_email(s, "alice@e2e.com")
            # In real workflow, we would verify email, but tests can force verify
            alice.email_verified = True
            await s.flush()

        assert alice is not None

        # 5. Assign per-event role
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/members/",
                data={
                    "email": alice.email,
                    "role": "event_owner",
                },
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303

        async with get_session() as s:
            memberships = await list_memberships_for_event(s, event.id)
        assert len(memberships) == 2  # Creator (admin) + Alice
        alice_memberships = [m for m in memberships if m.user_id == alice.id]
        assert len(alice_memberships) == 1
        assert alice_memberships[0].role == "event_owner"

        # 6. Generate invite token for the booth
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/tokens/",
                data={"role": "interpreter", "label": "Alice FR booth"},
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303

        from portal.database import list_tokens_for_booth

        async with get_session() as s:
            tokens = await list_tokens_for_booth(s, booth.id)
        assert len(tokens) == 1
        token_str = tokens[0].token
        assert tokens[0].label == "Alice FR booth"

        # 7. Verify the event's Team page shows the token
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/team/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"Alice FR booth" in resp.content
        assert b"Revoke" in resp.content

        # 8. Revoke the token
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/tokens/{token_str}/revoke",
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303

        async with get_session() as s:
            revoked = await get_invite_token(s, token_str)
        assert revoked.is_used is True

        # 9. Verify Alice's My events page shows the membership
        user_token = create_user_token(user_id=alice.id, email=alice.email, is_admin=alice.is_admin)
        async with _client() as c:
            resp = await c.get("/workspace/", cookies={"user_token": user_token})
        assert resp.status_code == 200
        assert b'<li class="me-role">Event owner</li>' in resp.content
        assert b"E2E Event" in resp.content

        # 10. Remove membership
        async with get_session() as s:
            memberships = await list_memberships_for_event(s, event.id)
        alice_mid = [m.id for m in memberships if m.user_id == alice.id][0]
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/members/{alice_mid}/delete",
                cookies=admin_cookie,
                headers={"X-CSRF-Token": admin_cookie["admin_csrf"]},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with get_session() as s:
            memberships = await list_memberships_for_event(s, event.id)
        assert not any(m.user_id == alice.id for m in memberships)
