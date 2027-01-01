"""Tests for the admin panel routes (Phase 3, Step 4).

Covers:
- Admin sign-in redirect and logout flow
- require_owner_or_coordinator() guard (403 without cookie)
- CRUD operations for events, rooms, booths
- Dashboard with live status
- Booth detail with WHEP URL and participant roster
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import pkgutil
import re
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.routing import APIRoute

os.environ["BOOTH_ACCESS_TOKEN"] = ""

from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import pytest
import sqlalchemy as sa
from sqlalchemy import Update, func, select
from sqlalchemy.ext.asyncio import AsyncSession

import portal.routers
from portal.auth import ADMIN_CSRF_COOKIE, create_user_token, decode_token, generate_admin_csrf_token, hash_password
from portal.database import (
    configure,
    dispose,
    get_session,
    get_user_by_email,
    init_db,
    list_memberships_for_booth,
    list_memberships_for_event,
    list_memberships_for_room,
)
from portal.models import EventAPIKey, User

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
async def setup_db():
    """Set up an in-memory database for the FastAPI app."""
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
async def concurrent_db(setup_db, tmp_path: Path):
    """Give overlapping requests separate connections and real transaction isolation."""
    await dispose()
    configure(f"sqlite+aiosqlite:///{tmp_path / 'concurrent.db'}")
    await init_db()


@pytest.fixture
async def seeded_admin():
    """Create a real, active site administrator in the database."""
    from portal.database import create_user, get_session

    async with get_session() as s:
        user = await create_user(
            s,
            email="admin@example.com",
            display_name="Admin",
            password_hash=hash_password("test-admin-pass"),
            is_admin=True,
        )
    return user


@pytest.fixture
async def admin_cookie(seeded_admin):
    """Return a dict with the user_token cookie for authenticated admin requests.

    Authorization is checked against the database, so the token must belong to a
    real administrator row rather than a phantom id.
    """
    token = create_user_token(user_id=seeded_admin.id, email="admin@example.com", is_admin=True)
    return {"user_token": token}


@pytest.fixture
def allow_event_creation(monkeypatch):
    from portal.routers import admin

    monkeypatch.setattr(admin, "check_rate_limit", lambda *args, **kwargs: True)


@pytest.fixture
async def seed_event():
    """Seed an event, room, and booth."""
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


@pytest.fixture
async def room_scope_events():
    """Two event rooms with an owner scoped only to the first event."""
    from portal.database import (
        create_booth,
        create_event,
        create_invite_token,
        create_room,
        create_user,
        get_session,
        set_booth_membership,
        set_event_membership,
        set_room_membership,
    )

    async with get_session() as s:
        event_a = await create_event(s, slug="scope-a", display_name="Event A")
        event_b = await create_event(s, slug="scope-b", display_name="Event B")
        room_a = await create_room(s, event_id=event_a.id, display_name="A room")
        room_b = await create_room(s, event_id=event_b.id, display_name="B room")
        booth_a = await create_booth(
            s, event_id=event_a.id, room_id=room_a.id, language_code="en", language_name="English"
        )
        booth_b = await create_booth(
            s, event_id=event_b.id, room_id=room_b.id, language_code="fr", language_name="French"
        )
        invite_b = await create_invite_token(s, booth_id=booth_b.id, role="interpreter")
        owner = await create_user(s, email="scope-owner@example.com", display_name="Owner A")
        member = await create_user(s, email="scope-member@example.com", display_name="Interpreter B")
        coordinator = await create_user(s, email="scope-coordinator@example.com", display_name="Coordinator A")
        await set_event_membership(s, user_id=owner.id, event_id=event_a.id, role="event_owner")
        booth_membership = await set_booth_membership(s, user_id=member.id, booth_id=booth_b.id, role="interpreter")
        await set_room_membership(s, user_id=coordinator.id, room_id=room_a.id, role="room_coordinator")

        return {
            "event_a": event_a.id,
            "event_b": event_b.id,
            "room_a": room_a.id,
            "room_b": room_b.id,
            "booth_a": booth_a.id,
            "booth_b": booth_b.id,
            "invite_b": invite_b.token,
            "booth_membership_b": booth_membership.id,
            "owner_cookie": {"user_token": create_user_token(user_id=owner.id, email=owner.email)},
            "coordinator_cookie": {"user_token": create_user_token(user_id=coordinator.id, email=coordinator.email)},
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def resolve_relay_attr(html: str) -> str:
    """The relay WHEP URL the interpreter page hands the browser."""
    import re

    m = re.search(r"data-relay-whep-url='([^']*)'", html)
    assert m, "the relay attribute is not in the page at all, so a match proves nothing"
    return m.group(1)


def _raw_client():
    from httpx import ASGITransport, AsyncClient

    from fastapi_app import app

    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


def _client():
    from urllib.parse import urlsplit

    class CSRFAsyncClient:
        def __init__(self, client):
            self._client = client

        async def __aenter__(self):
            await self._client.__aenter__()
            return self

        async def __aexit__(self, *args):
            return await self._client.__aexit__(*args)

        def __getattr__(self, name):
            return getattr(self._client, name)

        async def get(self, url, **kwargs):
            return await self.request("GET", url, **kwargs)

        async def post(self, url, **kwargs):
            return await self.request("POST", url, **kwargs)

        async def put(self, url, **kwargs):
            return await self.request("PUT", url, **kwargs)

        async def patch(self, url, **kwargs):
            return await self.request("PATCH", url, **kwargs)

        async def delete(self, url, **kwargs):
            return await self.request("DELETE", url, **kwargs)

        async def request(self, method, url, **kwargs):
            path = urlsplit(str(url)).path
            is_admin_path = (
                path == "/admin"
                or path.startswith("/admin/")
                or path == "/api/admin"
                or path.startswith("/api/admin/")
                or path == "/workspace"
                or path.startswith("/workspace/")
                or path == "/api/workspace"
                or path.startswith("/api/workspace/")
                or path.startswith("/api/rooms/")
            )
            is_mutation = method.upper() in {"POST", "PUT", "PATCH", "DELETE"}

            if is_admin_path and is_mutation:
                original_cookies = kwargs.get("cookies")
                bootstrap = await self._client.get(
                    "/admin/events/",
                    cookies=original_cookies,
                )
                csrf_token = bootstrap.cookies.get("admin_csrf") or self._client.cookies.get("admin_csrf")

                if csrf_token:
                    cookies = dict(self._client.cookies)
                    if original_cookies:
                        cookies.update(dict(original_cookies))
                    cookies["admin_csrf"] = csrf_token
                    kwargs["cookies"] = cookies

                    headers = dict(kwargs.get("headers") or {})
                    headers["X-CSRF-Token"] = csrf_token
                    kwargs["headers"] = headers

            return await self._client.request(method, url, **kwargs)

    return CSRFAsyncClient(_raw_client())


async def _admin_csrf(client, admin_cookie):
    response = await client.get("/admin/events/", cookies=admin_cookie)
    assert response.status_code == 200

    csrf_token = response.cookies.get("admin_csrf")
    assert csrf_token

    cookies = {**admin_cookie, "admin_csrf": csrf_token}
    return cookies, csrf_token


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cookie_token", "submitted_token", "transport", "expected_status"),
    [
        (None, None, "form", 403),
        ("cookie-token", None, "form", 403),
        ("cookie-token", "wrong-token", "form", 403),
        (None, "submitted-token", "header", 403),
        ("valid-token", "valid-token", "form", 200),
        ("valid-token", "valid-token", "header", 200),
    ],
)
async def test_admin_csrf_validation(
    admin_cookie,
    seeded_admin,
    cookie_token,
    submitted_token,
    transport,
    expected_status,
):
    cookies = dict(admin_cookie)
    if cookie_token == "valid-token":
        from portal.auth import decode_token, generate_admin_csrf_token

        payload = decode_token(cookies["user_token"])
        session_id = str(payload.get("jti") or "anonymous")
        cookie_token = generate_admin_csrf_token(session_id)
        submitted_token = cookie_token
    if cookie_token is not None:
        cookies["admin_csrf"] = cookie_token

    headers = {
        "Origin": "http://test",
        "Accept": "application/json",
    }
    data = {"field": "verified", "value": "true"}

    if transport == "form" and submitted_token is not None:
        data["csrf_token"] = submitted_token
    elif transport == "header" and submitted_token is not None:
        headers["X-CSRF-Token"] = submitted_token

    async with _raw_client() as client:
        response = await client.post(
            f"/admin/users/{seeded_admin.id}/access",
            cookies=cookies,
            headers=headers,
            data=data,
            follow_redirects=False,
        )

    assert response.status_code == expected_status


@pytest.mark.anyio
async def test_admin_csrf_accepts_session_bound_json_header(seeded_admin):
    from portal.auth import create_user_token, decode_token, generate_admin_csrf_token

    user_token = create_user_token(
        user_id=seeded_admin.id,
        email=seeded_admin.email,
        is_admin=True,
    )
    session_id = decode_token(user_token)["jti"]
    csrf_token = generate_admin_csrf_token(session_id)

    async with _raw_client() as client:
        response = await client.post(
            f"/admin/users/{seeded_admin.id}/access",
            cookies={
                "user_token": user_token,
                "admin_csrf": csrf_token,
            },
            headers={
                "Origin": "http://test",
                "X-CSRF-Token": csrf_token,
                "Accept": "application/json",
            },
            data={"field": "verified", "value": "true"},
            follow_redirects=False,
        )

    assert response.status_code == 200, response.text


@pytest.mark.anyio
async def test_admin_csrf_token_cannot_be_reused_across_sessions(seeded_admin):
    from portal.auth import (
        create_user_token,
        generate_admin_csrf_token,
    )

    session_a = create_user_token(
        user_id=seeded_admin.id,
        email=seeded_admin.email,
        is_admin=True,
    )
    session_b = create_user_token(
        user_id=seeded_admin.id,
        email=seeded_admin.email,
        is_admin=True,
    )

    csrf_token_a = generate_admin_csrf_token(decode_token(session_a)["jti"])

    async with _raw_client() as client:
        response = await client.post(
            f"/admin/users/{seeded_admin.id}/access",
            cookies={
                "user_token": session_b,
                "admin_csrf": csrf_token_a,
            },
            headers={
                "Origin": "http://test",
                "X-CSRF-Token": csrf_token_a,
            },
            data={"field": "verified", "value": "true"},
            follow_redirects=False,
        )

    assert response.status_code == 403


@pytest.mark.anyio
async def test_admin_mutation_routes_require_csrf():
    """Every state-changing management route carries the CSRF check, in whichever router it lives."""
    import importlib
    import pkgutil

    from fastapi.routing import APIRoute

    import portal.routers
    from portal.auth import require_admin_csrf

    management_prefixes = ("/admin/", "/api/admin/", "/api/rooms/", "/account/")
    mutating_methods = {"POST", "PUT", "PATCH", "DELETE"}
    checked = 0
    missing = []

    for module_info in pkgutil.iter_modules(portal.routers.__path__):
        router = getattr(importlib.import_module(f"portal.routers.{module_info.name}"), "router", None)
        for route in getattr(router, "routes", []):
            if not isinstance(route, APIRoute) or not route.path.startswith(management_prefixes):
                continue
            if not (route.methods or set()).intersection(mutating_methods):
                continue
            checked += 1
            if not any(dependency.call is require_admin_csrf for dependency in route.dependant.dependencies):
                missing.append(f"{','.join(sorted(route.methods or set()))} {route.path}")

    assert checked > 60, "The route inventory looks empty; the check would pass without checking anything."
    assert not missing, "Mutation routes missing route-level CSRF dependency:\n" + "\n".join(missing)


@pytest.mark.anyio
async def test_management_routes_turn_away_signed_out_visitors():
    """No management route answers a signed-out visitor with anything but 401/403 or a sign-in redirect (#1476)."""
    management_prefixes = ("/admin", "/api/admin", "/workspace", "/api/workspace", "/mission-control")
    # A valid CSRF token for the signed-out session and a same-origin Origin header, so a passing CSRF
    # or origin check can't hide a missing sign-in check.
    csrf_token = generate_admin_csrf_token("anonymous")
    checked = 0
    answered = []

    async with _raw_client() as client:
        client.cookies.set(ADMIN_CSRF_COOKIE, csrf_token)
        for module_info in pkgutil.iter_modules(portal.routers.__path__):
            router = getattr(importlib.import_module(f"portal.routers.{module_info.name}"), "router", None)
            for route in getattr(router, "routes", []):
                if not isinstance(route, APIRoute):
                    continue
                if not any(
                    route.path == prefix or route.path.startswith(f"{prefix}/") for prefix in management_prefixes
                ):
                    continue
                url = re.sub(r"\{[^}]+\}", "1", route.path)
                for method in sorted((route.methods or set()) - {"HEAD", "OPTIONS"}):
                    response = await client.request(
                        method,
                        url,
                        headers={"accept": "application/json", "Origin": "http://test", "X-CSRF-Token": csrf_token},
                        follow_redirects=False,
                    )
                    checked += 1
                    location = urlsplit(response.headers.get("location", ""))
                    if response.status_code in (401, 403) or (response.is_redirect and location.path == "/login"):
                        continue
                    answered.append(f"{method} {route.path} -> {response.status_code} {location.geturl()}")

    assert checked > 100, "The route inventory looks empty; the check would pass without checking anything."
    assert not answered, "Management routes answered a signed-out visitor:\n" + "\n".join(answered)


@pytest.mark.anyio
async def test_management_post_forms_carry_the_csrf_field():
    """A new admin form without the hidden field would only fail in the browser, so check the templates."""
    import re
    from pathlib import Path

    templates = Path(__file__).resolve().parents[1] / "portal" / "templates"
    pages = [*sorted((templates / "admin").rglob("*.html")), *sorted(templates.glob("account*.html"))]
    forms = 0
    missing = []
    for page in pages:
        text = page.read_text()
        for match in re.finditer(r"<form\b[^>]*>", text, re.S | re.I):
            if not re.search(r"method\s*=\s*[\"']?post", match.group(0), re.I):
                continue
            forms += 1
            if 'name="csrf_token"' not in text[match.end() : text.find("</form>", match.end())]:
                missing.append(f"{page.relative_to(templates)}:{text.count(chr(10), 0, match.start()) + 1}")

    assert forms > 40, "No POST forms found; the check would pass without checking anything."
    assert not missing, "POST forms without a csrf_token field:\n" + "\n".join(missing)


@pytest.mark.anyio
async def test_reviewer_post_routes_reject_missing_csrf(admin_cookie, seeded_admin):
    cookies = dict(admin_cookie)
    cookies.pop("admin_csrf", None)

    paths = [
        f"/admin/users/{seeded_admin.id}/access",
        f"/admin/users/{seeded_admin.id}/delete",
        "/admin/hosting-access/requests/1/grant",
        "/admin/hosting-access/requests/1/decline",
        "/account/profile",
        "/account/hosting-request",
    ]

    for path in paths:
        async with _raw_client() as client:
            response = await client.post(
                path,
                cookies=cookies,
                headers={"Origin": "http://test"},
                data={},
                follow_redirects=False,
            )

        assert response.status_code == 403, (
            f"Expected 403 for POST {path} without a CSRF token, got {response.status_code}: {response.text}"
        )


class _InlineScripts(HTMLParser):
    """Collect the attributes of every script a strict CSP would block: no `src` and not a JSON data block."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "script" and "src" not in attributes and attributes.get("type") != "application/json":
            self.found.append(attributes)


def _inline_scripts(html: str) -> list[dict[str, str | None]]:
    parser = _InlineScripts()
    parser.feed(html)
    return parser.found


def _booth_detail_config(html: str) -> dict:
    """The JSON data block booth-detail.js reads on the booth page."""
    match = re.search(r'<script type="application/json" id="booth-detail-config">(.*?)</script>', html, re.S)
    assert match is not None
    return json.loads(match.group(1))


async def _update_row(model, row_id: int, **fields) -> None:
    from portal.database import get_session

    async with get_session() as s:
        row = await s.get(model, row_id)
        assert row is not None
        for name, value in fields.items():
            setattr(row, name, value)


# ---------------------------------------------------------------------------
# Login / Logout tests
# ---------------------------------------------------------------------------


class TestAdminLogin:
    """Admins sign in through the shared ``/login`` page (#752)."""

    @pytest.fixture(autouse=True)
    def isolated_login_limits(self, monkeypatch):
        import portal.rate_limit

        monkeypatch.setattr(portal.rate_limit, "_rates", {})

    @pytest.mark.anyio
    async def test_admin_login_page_redirects_to_shared_sign_in(self):
        async with _client() as c:
            resp = await c.get("/admin/login", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/login?next=/admin/"

    @pytest.mark.anyio
    async def test_admin_login_form_post_is_gone(self):
        async with _client() as c:
            resp = await c.post(
                "/admin/login",
                data={"email": "admin@example.com", "password": "test-admin-pass"},
                follow_redirects=False,
            )
        assert resp.status_code == 405
        assert "user_token" not in resp.headers.get("set-cookie", "")

    @pytest.mark.anyio
    async def test_admin_signs_in_through_shared_page(self):
        from portal.database import create_user, get_session

        async with get_session() as s:
            admin = await create_user(
                s,
                email="admin@example.com",
                display_name="Admin",
                password_hash=hash_password("test-admin-pass"),
                email_verified=True,
                is_admin=True,
            )

        async with _client() as c:
            resp = await c.post(
                "/login",
                data={"email": "admin@example.com", "password": "test-admin-pass", "next_url": "/admin/"},
                follow_redirects=False,
            )
            assert resp.status_code == 303
            assert resp.headers["location"] == "/admin/"
            token_val = resp.cookies.get("user_token")
            payload = decode_token(token_val)
            assert payload["sub"] == str(admin.id)
            assert payload["is_admin"] is True

            dashboard = await c.get("/admin/", cookies={"user_token": token_val})
        assert dashboard.status_code == 200

    @pytest.mark.anyio
    async def test_login_rejects_unverified_admin(self):
        from portal.database import create_user, get_session

        async with get_session() as session:
            await create_user(
                session,
                email="unverified@example.com",
                display_name="Unverified admin",
                password_hash=hash_password("test-admin-pass"),
                is_admin=True,
                email_verified=False,
            )
        async with _client() as client:
            response = await client.post(
                "/login",
                data={"email": "unverified@example.com", "password": "test-admin-pass", "next_url": "/admin/"},
                follow_redirects=False,
            )
        assert response.status_code == 403
        assert "Invalid email or password." in response.text
        assert "Please verify your email address first." not in response.text
        assert "user_token" not in response.cookies

    @pytest.mark.anyio
    async def test_login_fails_closed_when_legacy_password_is_set(self, monkeypatch, setup_db):
        """A removed shared secret must never regain access through the environment."""
        monkeypatch.setenv("ADMIN_PASSWORD", "legacy-shared-secret")

        async with _client() as c:
            resp = await c.post(
                "/login",
                data={"email": "admin@example.com", "password": "legacy-shared-secret", "next_url": "/admin/"},
                follow_redirects=False,
            )

        assert resp.status_code == 403
        assert "user_token" not in resp.headers.get("set-cookie", "")

    @pytest.mark.anyio
    async def test_login_rejects_inactive_admin(self, setup_db):
        """An administrator whose account has been deactivated cannot sign in."""
        from portal.database import create_user, get_session, update_user_active

        async with get_session() as s:
            user = await create_user(
                s,
                email="inactive-admin@example.com",
                display_name="Inactive Admin",
                password_hash=hash_password("test-admin-pass"),
                email_verified=True,
                is_admin=True,
            )
            await update_user_active(s, user.id, is_active=False)

        async with _client() as c:
            resp = await c.post(
                "/login",
                data={"email": "inactive-admin@example.com", "password": "test-admin-pass", "next_url": "/admin/"},
                follow_redirects=False,
            )
        assert resp.status_code == 403
        assert "user_token" not in resp.headers.get("set-cookie", "")

    @pytest.mark.anyio
    async def test_documented_break_glass_recovery_procedure(self, setup_db):
        """Verify the documented break-glass recovery SQL procedure promotes an account safely."""
        from sqlalchemy import text

        from portal.database import create_user, get_session

        async with get_session() as s:
            await create_user(
                s,
                email="operator@example.com",
                display_name="Operator",
                password_hash=hash_password("operator-pass"),
                email_verified=True,
                is_admin=False,
            )

        async with _client() as c:
            # 1. The operator can sign in, but is not yet allowed into the admin panel
            login = await c.post(
                "/login",
                data={"email": "operator@example.com", "password": "operator-pass", "next_url": "/admin/"},
                follow_redirects=False,
            )
            assert login.status_code == 303
            token_val = login.cookies.get("user_token")
            assert token_val is not None
            denied = await c.get("/admin/", cookies={"user_token": token_val})
            assert denied.status_code == 403

            # 2. Execute documented break-glass recovery SQL from docs/admin-password-removal-migration.md
            async with get_session() as s:
                await s.execute(text("UPDATE users SET is_admin = 1 WHERE email = 'operator@example.com'"))
                await s.commit()

            # 3. Authorization follows the database, so the same session now reaches the panel
            dashboard = await c.get("/admin/", cookies={"user_token": token_val})
            assert dashboard.status_code == 200

    @pytest.mark.anyio
    async def test_login_preserves_password_whitespace(self, setup_db):
        """Passwords are compared verbatim; they must not be stripped."""
        from portal.database import create_user, get_session

        async with get_session() as s:
            await create_user(
                s,
                email="spacey-admin@example.com",
                display_name="Spacey Admin",
                password_hash=hash_password(" padded-pass "),
                email_verified=True,
                is_admin=True,
            )

        async with _client() as c:
            stripped = await c.post(
                "/login",
                data={"email": "spacey-admin@example.com", "password": "padded-pass", "next_url": "/admin/"},
                follow_redirects=False,
            )
            verbatim = await c.post(
                "/login",
                data={"email": "spacey-admin@example.com", "password": " padded-pass ", "next_url": "/admin/"},
                follow_redirects=False,
            )

        # The trimmed password must not match a credential whose spaces are real.
        assert stripped.status_code == 403
        # The exact credential still signs in.
        assert verbatim.status_code == 303
        assert verbatim.headers["location"] == "/admin/"
        assert "user_token" in verbatim.headers.get("set-cookie", "")

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("base_url", "headers", "expected_secure"),
        [
            ("http://test", {}, False),
            ("https://test", {}, True),
            ("http://test", {"x-forwarded-proto": "https"}, True),
        ],
    )
    async def test_admin_csrf_cookie_secure_flag(self, base_url, headers, expected_secure, monkeypatch):
        from httpx import ASGITransport, AsyncClient

        from fastapi_app import app
        from portal.config import settings

        # A plain-HTTP deployment: the flag then follows the request, as it does for user_token.
        monkeypatch.setattr(settings, "public_base_url", "http://test")

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url=base_url,
            headers=headers,
        ) as client:
            response = await client.get("/admin/login")

        csrf_cookies = [
            value for value in response.headers.get_list("set-cookie") if value.lower().startswith("admin_csrf=")
        ]
        assert csrf_cookies, "Expected middleware to set admin_csrf"
        assert ("; secure" in csrf_cookies[0].lower()) is expected_secure

    @pytest.mark.anyio
    async def test_logout_clears_current_and_legacy_cookies(self):
        async with _raw_client() as client:
            response = await client.get("/logout", follow_redirects=False)

        assert response.status_code == 303

        set_cookie_headers = response.headers.get_list("set-cookie")
        for cookie_name in ("user_token", "session_token", "admin_token", "admin_csrf"):
            matching_headers = [
                header
                for header in set_cookie_headers
                if header.split("=", 1)[0].strip().lower() == cookie_name.lower()
            ]
            assert matching_headers, f"Expected logout to clear {cookie_name}"
            assert any("max-age=0" in header.lower() or "expires=" in header.lower() for header in matching_headers), (
                f"Expected {cookie_name} to expire on logout"
            )

    @pytest.mark.anyio
    async def test_logout_clears_cookie(self):
        async with _client() as c:
            resp = await c.get("/admin/logout", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/login"

    @pytest.mark.anyio
    async def test_login_rotates_csrf_token_and_rejects_old_token(self):
        from portal.database import create_user, get_session

        async with get_session() as session:
            user = await create_user(
                session,
                email="csrf-rotation@example.com",
                display_name="CSRF Rotation Admin",
                password_hash=hash_password("test-admin-pass"),
                email_verified=True,
                is_admin=True,
            )

        async with _raw_client() as client:
            # Obtain the pre-login CSRF token.
            await client.get("/admin/login", follow_redirects=False)
            old_token = client.cookies.get("admin_csrf")
            assert old_token

            # Successful login must replace it.
            response = await client.post(
                "/login",
                data={
                    "email": "csrf-rotation@example.com",
                    "password": "test-admin-pass",
                    "next_url": "/admin/",
                },
                follow_redirects=False,
            )
            assert response.status_code == 303

            new_token = client.cookies.get("admin_csrf")
            assert new_token
            assert new_token != old_token

            # The new cookie must not validate the old submitted token.
            response = await client.post(
                f"/admin/users/{user.id}/access",
                json={},
                headers={"X-CSRF-Token": old_token},
            )
            assert response.status_code == 403


class TestStaleAdminToken:
    """Authorization must follow current database state, not the token's claims.

    A ``user_token`` lives for ``jwt_expiry_seconds`` (24h by default), so if the
    ``is_admin`` claim alone were trusted, demoting, deactivating, or deleting an
    administrator would not revoke their access until the token expired.
    """

    @staticmethod
    async def _make_admin(email="stale-admin@example.com"):
        from portal.database import create_user, get_session

        async with get_session() as s:
            user = await create_user(
                s,
                email=email,
                display_name="Stale Admin",
                password_hash=hash_password("test-admin-pass"),
                is_admin=True,
            )
        return user

    @pytest.mark.anyio
    async def test_active_admin_token_allowed(self, setup_db):
        """Baseline: an active admin with a valid token can reach the dashboard."""
        user = await self._make_admin()
        cookie = {"user_token": create_user_token(user_id=user.id, email=user.email, is_admin=True)}

        async with _client() as c:
            resp = await c.get("/admin/", cookies=cookie)
        assert resp.status_code == 200

    @pytest.mark.anyio
    async def test_demoted_admin_token_denied(self, setup_db):
        """A token issued while admin, then demoted in the DB, must be denied."""
        user = await self._make_admin()
        cookie = {"user_token": create_user_token(user_id=user.id, email=user.email, is_admin=True)}

        from sqlalchemy import update as sa_update

        from portal.database import get_session
        from portal.models import User

        async with get_session() as s:
            await s.execute(sa_update(User).where(User.id == user.id).values(is_admin=False))

        async with _client() as c:
            resp = await c.get("/admin/", cookies=cookie)
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_deactivated_admin_token_denied(self, setup_db):
        """A token issued while admin, then deactivated in the DB, must be denied."""
        user = await self._make_admin()
        cookie = {"user_token": create_user_token(user_id=user.id, email=user.email, is_admin=True)}

        from portal.database import get_session, update_user_active

        async with get_session() as s:
            await update_user_active(s, user.id, is_active=False)

        async with _client() as c:
            resp = await c.get("/admin/", cookies=cookie)
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_deleted_admin_token_denied(self, setup_db):
        """A token for an administrator who no longer exists must be denied."""
        user = await self._make_admin()
        cookie = {"user_token": create_user_token(user_id=user.id, email=user.email, is_admin=True)}

        from portal.database import delete_user, get_session

        async with get_session() as s:
            await delete_user(s, user.id)

        async with _client() as c:
            resp = await c.get("/admin/", cookies=cookie)
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_demoted_admin_token_denied_on_admin_route(self, setup_db):
        """Admin-only routes (e.g. /admin/users/) also honour the demotion."""
        user = await self._make_admin()
        cookie = {"user_token": create_user_token(user_id=user.id, email=user.email, is_admin=True)}

        from sqlalchemy import update as sa_update

        from portal.database import get_session
        from portal.models import User

        async with get_session() as s:
            await s.execute(sa_update(User).where(User.id == user.id).values(is_admin=False))

        async with _client() as c:
            resp = await c.get("/admin/users/", cookies=cookie)
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_event_owner_denied_on_admin_route(self, seed_event):
        """A normal event owner cannot reach Admin-only routes (e.g. /admin/users/)."""
        event, _, _ = seed_event
        from portal.database import create_user, get_session, set_event_membership

        async with get_session() as s:
            user = await create_user(
                s,
                email="event-owner-only@example.com",
                display_name="Event Owner Only",
                password_hash=hash_password("owner-pass"),
                is_admin=False,
            )
            await set_event_membership(s, user_id=user.id, event_id=event.id, role="event_owner")

        cookie = {"user_token": create_user_token(user_id=user.id, email=user.email, is_admin=False)}
        async with _client() as c:
            resp = await c.get("/admin/users/", cookies=cookie)
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Guard tests
# ---------------------------------------------------------------------------


class TestRequireAdmin:
    @pytest.mark.anyio
    async def test_dashboard_requires_auth(self):
        async with _client() as c:
            resp = await c.get("/admin/", follow_redirects=False)
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_event_list_requires_auth(self):
        async with _client() as c:
            resp = await c.get("/admin/events/", follow_redirects=False)
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_dashboard_with_valid_cookie(self, admin_cookie):
        async with _client() as c:
            resp = await c.get("/admin/", cookies=admin_cookie)
        assert resp.status_code == 200

    @pytest.mark.anyio
    async def test_confirm_popup_is_a_labelled_dialog(self, admin_cookie):
        async with _client() as c:
            resp = await c.get("/admin/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert '<dialog id="custom-confirm-modal"' in resp.text
        assert 'aria-labelledby="custom-confirm-message"' in resp.text
        assert '<div id="custom-confirm-modal"' not in resp.text

    @pytest.mark.anyio
    async def test_invalid_cookie_rejected(self):
        async with _client() as c:
            resp = await c.get("/admin/", cookies={"user_token": "garbage"})
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_room_only_route_allowed_for_event_owner(self, seed_event):
        """An event owner is authorized for room-only routes within their event."""
        event, room, _ = seed_event
        from portal.database import create_user, get_session, set_event_membership

        async with get_session() as s:
            user = await create_user(
                s,
                email="owner@example.com",
                display_name="Event Owner",
                password_hash=hash_password("owner-pass"),
            )
            await set_event_membership(s, user_id=user.id, event_id=event.id, role="event_owner")

        cookie = {"user_token": create_user_token(user_id=user.id, email=user.email, is_admin=False)}
        async with _client() as c:
            resp = await c.get(f"/api/rooms/{room.id}/floor-transcription/status", cookies=cookie)
        assert resp.status_code == 200

    @pytest.mark.anyio
    async def test_room_only_route_denied_for_other_event_owner(self, seed_event):
        """An event owner of a different event is denied on room-only routes."""
        _, room, _ = seed_event
        from portal.database import create_event, create_user, get_session, set_event_membership

        async with get_session() as s:
            other_event = await create_event(s, slug="othercon", display_name="OtherCon")
            user = await create_user(
                s,
                email="other-owner@example.com",
                display_name="Other Owner",
                password_hash=hash_password("owner-pass"),
            )
            await set_event_membership(s, user_id=user.id, event_id=other_event.id, role="event_owner")

        cookie = {"user_token": create_user_token(user_id=user.id, email=user.email, is_admin=False)}
        async with _client() as c:
            resp = await c.get(f"/api/rooms/{room.id}/floor-transcription/status", cookies=cookie)
        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_room_only_route_allowed_for_room_coordinator(self, seed_event):
        """A room coordinator is authorized for room-only routes for their room."""
        _, room, _ = seed_event
        from portal.database import create_user, get_session, set_room_membership

        async with get_session() as s:
            user = await create_user(
                s,
                email="coord@example.com",
                display_name="Room Coord",
                password_hash=hash_password("coord-pass"),
            )
            await set_room_membership(s, user_id=user.id, room_id=room.id, role="room_coordinator")

        cookie = {"user_token": create_user_token(user_id=user.id, email=user.email, is_admin=False)}
        async with _client() as c:
            resp = await c.get(f"/api/rooms/{room.id}/floor-transcription/status", cookies=cookie)
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Home page
# ---------------------------------------------------------------------------


class TestHomePage:
    @pytest.mark.anyio
    async def test_home_renders(self):
        async with _client() as c:
            resp = await c.get("/")
        assert resp.status_code == 200
        assert b"VoxBento" in resp.content

    @pytest.fixture
    async def named_event(self):
        from portal.database import create_booth, create_event, create_room, get_session

        async with get_session() as s:
            event = await create_event(s, slug="zephyr-2031", display_name="Zephyr Summit 2031")
            room = await create_room(s, event_id=event.id, display_name="Quartz Hall")
            booth = await create_booth(
                s, event_id=event.id, room_id=room.id, language_code="ja", language_name="Zephyrese"
            )
        return event, booth

    @staticmethod
    def _assert_no_events(html: str):
        for text in ("Zephyr Summit 2031", "Quartz Hall", "Zephyrese", "/listener/zephyr-2031"):
            assert text not in html
        for text in ("Live Dashboard", "Public Events", "Your Assigned Booths", "Enterprise-Ready"):
            assert text not in html

    @pytest.mark.anyio
    async def test_home_hides_events_from_anonymous_visitors(self, named_event):
        async with _client() as c:
            resp = await c.get("/")
        assert resp.status_code == 200
        self._assert_no_events(resp.text)
        assert "Make Every Event Multilingual" in resp.text

    @pytest.mark.anyio
    async def test_home_hides_events_and_booths_from_signed_in_interpreter(self, named_event):
        from portal.database import create_user, get_session, set_booth_membership

        _, booth = named_event
        async with get_session() as s:
            user = await create_user(s, email="interp@example.com", display_name="Interp")
            await set_booth_membership(s, user_id=user.id, booth_id=booth.id, role="interpreter")
        cookies = {"user_token": create_user_token(user_id=user.id, email=user.email)}
        async with _client() as c:
            resp = await c.get("/", cookies=cookies)
        assert resp.status_code == 200
        self._assert_no_events(resp.text)

    @pytest.mark.anyio
    async def test_home_dashboard_link_goes_to_interpreter_lobby_for_booth_only_user(self, named_event):
        from portal.database import create_user, get_session, set_booth_membership

        _, booth = named_event
        async with get_session() as s:
            user = await create_user(s, email="interp@example.com", display_name="Interp")
            await set_booth_membership(s, user_id=user.id, booth_id=booth.id, role="interpreter")
        cookies = {"user_token": create_user_token(user_id=user.id, email=user.email)}
        async with _client() as c:
            resp = await c.get("/", cookies=cookies)
        assert 'href="/interpreter"' in resp.text
        assert 'href="/account"' in resp.text

    @pytest.mark.anyio
    async def test_home_dashboard_link_stays_on_account_without_memberships(self):
        from portal.database import create_user, get_session

        async with get_session() as s:
            user = await create_user(s, email="plain@example.com", display_name="Plain")
        cookies = {"user_token": create_user_token(user_id=user.id, email=user.email)}
        async with _client() as c:
            resp = await c.get("/", cookies=cookies)
        assert 'href="/interpreter"' not in resp.text

    @pytest.mark.anyio
    async def test_home_hides_events_from_event_owner_and_links_to_workspace(self, named_event):
        from portal.database import create_user, get_session, set_event_membership

        event, _ = named_event
        async with get_session() as s:
            user = await create_user(s, email="owner@example.com", display_name="Owner")
            await set_event_membership(s, user_id=user.id, event_id=event.id, role="event_owner")
        cookies = {"user_token": create_user_token(user_id=user.id, email=user.email)}
        async with _client() as c:
            resp = await c.get("/", cookies=cookies)
        assert resp.status_code == 200
        self._assert_no_events(resp.text)
        assert 'href="/workspace/"' in resp.text


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


class TestDashboard:
    @pytest.mark.anyio
    async def test_dashboard_empty(self, admin_cookie):
        async with _client() as c:
            resp = await c.get("/admin/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"set up your first event" in resp.content

    @pytest.mark.anyio
    async def test_dashboard_shows_events(self, admin_cookie, seed_event):
        async with _client() as c:
            resp = await c.get("/admin/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"TestCon 2026" in resp.content
        assert b"English" in resp.content


# ---------------------------------------------------------------------------
# Event CRUD
# ---------------------------------------------------------------------------


class TestEventCRUD:
    @pytest.mark.anyio
    async def test_event_list(self, admin_cookie, seed_event):
        async with _client() as c:
            resp = await c.get("/admin/events/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"testcon" in resp.content

    @pytest.mark.anyio
    async def test_event_list_shows_readable_created_date(self, admin_cookie, seed_event):
        event, _, _ = seed_event
        async with _client() as c:
            resp = await c.get("/admin/events/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert event.created_at.strftime("%b %d, %Y, %H:%M").encode() in resp.content
        assert event.created_at.strftime("%Y-%m-%d").encode() not in resp.content

    @pytest.mark.anyio
    @pytest.mark.parametrize("search_term", ("SUMMIT", "fossasia"))
    async def test_event_list_searches_by_slug_or_display_name_case_insensitively(
        self, admin_cookie, seed_event, search_term
    ):
        from portal.database import create_event, get_session

        async with get_session() as session:
            await create_event(session, slug="community-summit-2026", display_name="FOSSASIA Community")

        async with _client() as c:
            resp = await c.get("/admin/events/", params={"search": search_term}, cookies=admin_cookie)

        assert resp.status_code == 200
        assert "FOSSASIA Community" in resp.text
        assert "community-summit-2026" in resp.text
        assert "testcon" not in resp.text
        assert f'value="{search_term}"' in resp.text
        assert '<label for="admin-event-search" class="search-label">Search events by name or slug</label>' in resp.text
        assert 'aria-label="Search events by name or slug"' in resp.text

    @pytest.mark.anyio
    @pytest.mark.parametrize("search_term", ("", "   "))
    async def test_event_list_empty_search_shows_all_events(self, admin_cookie, seed_event, search_term):
        from portal.database import create_event, get_session

        async with get_session() as session:
            await create_event(session, slug="unrelated-event", display_name="Unrelated Event")

        async with _client() as c:
            resp = await c.get("/admin/events/", params={"search": search_term}, cookies=admin_cookie)

        assert resp.status_code == 200
        assert "TestCon 2026" in resp.text
        assert "Unrelated Event" in resp.text
        assert 'value=""' in resp.text
        assert 'href="/admin/events/" class="btn">Clear</a>' not in resp.text

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("search_term", "literal_name", "near_match"),
        [
            ("Alpha_Beta", "Alpha_Beta", "AlphaXBeta"),
            ("Alpha%Beta", "Alpha%Beta", "AlphaXBeta"),
            ("Alpha\\Beta", "Alpha\\Beta", "AlphaBeta"),
        ],
    )
    async def test_event_list_search_treats_like_wildcards_literally(
        self, admin_cookie, search_term, literal_name, near_match
    ):
        from portal.database import create_event, get_session

        async with get_session() as session:
            await create_event(session, slug="literal-match", display_name=literal_name)
            await create_event(session, slug="near-match", display_name=near_match)

        async with _client() as c:
            resp = await c.get("/admin/events/", params={"search": search_term}, cookies=admin_cookie)

        assert resp.status_code == 200
        assert "literal-match" in resp.text
        assert "near-match" not in resp.text

    @pytest.mark.anyio
    async def test_event_list_pagination_url_encodes_search(self, admin_cookie):
        from portal.database import create_event, get_session

        search_term = "special&#"
        async with get_session() as session:
            for index in range(21):
                await create_event(
                    session,
                    slug=f"special-search-{index}",
                    display_name=f"{search_term} event {index}",
                )

        async with _client() as c:
            resp = await c.get("/admin/events/", params={"search": search_term}, cookies=admin_cookie)

        assert resp.status_code == 200
        assert 'href="?page=2&amp;search=special%26%23"' in resp.text

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("event_count", "requested_page", "expected_page"),
        [
            pytest.param(1, 2, 1, id="single-result"),
            pytest.param(21, 99, 2, id="last-page"),
        ],
    )
    async def test_event_list_clamps_out_of_range_search_page(
        self, admin_cookie, event_count, requested_page, expected_page
    ):
        from portal.database import create_event, get_session

        search_term = "pagination-target"
        async with get_session() as session:
            for index in range(event_count):
                await create_event(
                    session,
                    slug=f"{search_term}-{index}",
                    display_name=f"Pagination Target {index}",
                )

        async with _client() as c:
            resp = await c.get(
                "/admin/events/",
                params={"search": search_term, "page": requested_page},
                cookies=admin_cookie,
            )

        assert resp.status_code == 200
        assert f"Page {requested_page} is out of range. Showing page {expected_page}." in resp.text
        assert f'href="?page={expected_page}&amp;search={search_term}">View page {expected_page}</a>' in resp.text
        assert f"{search_term}-{event_count - 1}" in resp.text
        assert "No events match search" not in resp.text

    @pytest.mark.anyio
    async def test_event_list_out_of_range_page_with_no_matches_only_shows_empty_state(self, admin_cookie, seed_event):
        async with _client() as c:
            resp = await c.get(
                "/admin/events/",
                params={"search": "no-such-event", "page": 99},
                cookies=admin_cookie,
            )

        assert resp.status_code == 200
        assert "No events match search" in resp.text
        assert "Page 99 is out of range" not in resp.text
        assert "View page" not in resp.text

    @pytest.mark.anyio
    async def test_event_list_search_with_no_matches_shows_clearable_empty_state(self, admin_cookie, seed_event):
        async with _client() as c:
            resp = await c.get("/admin/events/", params={"search": "no-such-event"}, cookies=admin_cookie)

        assert resp.status_code == 200
        assert "No events match search" in resp.text
        assert 'name="search"' in resp.text
        assert 'href="/admin/events/" class="btn">Clear</a>' in resp.text
        assert "testcon" not in resp.text

    @pytest.mark.anyio
    async def test_create_event(self, admin_cookie):
        async with _client() as c:
            resp = await c.post(
                "/admin/events/",
                data={"slug": "newcon", "display_name": "NewCon 2026"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303
        # Verify it was created
        async with _client() as c:
            resp = await c.get("/admin/events/", cookies=admin_cookie)
        assert b"NewCon 2026" in resp.content

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("display_name", "expected_slug"),
        [
            ("Hyderabad AI Conference", "hyderabad-ai-conference"),
            ("Café Día", "cafe-dia"),
            ("AI—Conference", "ai-conference"),
            ("AI😀Summit", "ai-summit"),
            ("東京国際会議", None),
            ("హైదరాబాద్ సమావేశం", None),
            ("a" * 75, "a" * 64),
            (
                "FOSSASIA Summit 2027 Asia Pacific Open Source Technology Conference Bangkok",
                "fossasia-summit-2027-asia-pacific-open-source-technology",
            ),
            ("a" * 64, "a" * 64),
            ("a" * 60 + " Four", "a" * 60),
            ("a" * 60 + " xyz more", "a" * 60 + "-xyz"),
        ],
    )
    async def test_setup_creates_event_with_generated_slug(
        self, admin_cookie, allow_event_creation, display_name, expected_slug
    ):
        from portal.models import Event

        async with _client() as c:
            response = await c.post(
                "/admin/setup",
                data={"display_name": display_name},
                cookies=admin_cookie,
                follow_redirects=False,
            )

        assert response.status_code == 303
        assert response.headers["location"].endswith("/setup/rooms")
        async with get_session() as session:
            event = await session.scalar(select(Event).where(Event.display_name == display_name))

        assert event is not None
        if expected_slug is None:
            assert re.fullmatch(r"event-[a-f0-9]+", event.slug)
        else:
            assert event.slug == expected_slug
        assert len(event.slug) <= 64

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("first_name", "second_name", "first_slug", "second_slug"),
        [
            ("Collision Summit", "Collision Summit", "collision-summit", "collision-summit-2"),
            ("東京国際会議 2026", "大阪会議 2026", "2026", "2026-2"),
            ("a" * 64, "a" * 64, "a" * 64, "a" * 62 + "-2"),
        ],
    )
    async def test_setup_adds_suffix_for_generated_slug_collision(
        self, admin_cookie, allow_event_creation, first_name, second_name, first_slug, second_slug
    ):
        from portal.models import Event

        async with _client() as c:
            first = await c.post(
                "/admin/setup", data={"display_name": first_name}, cookies=admin_cookie, follow_redirects=False
            )
            second = await c.post(
                "/admin/setup", data={"display_name": second_name}, cookies=admin_cookie, follow_redirects=False
            )

        assert first.status_code == 303
        assert second.status_code == 303
        async with get_session() as session:
            slugs = list((await session.scalars(select(Event.slug).order_by(Event.id))).all())

        assert slugs == [first_slug, second_slug]

    @pytest.mark.anyio
    async def test_setup_tries_multiple_occupied_generated_suffixes(self, admin_cookie, allow_event_creation):
        from portal.database import create_event
        from portal.models import Event

        async with get_session() as session:
            for suffix in ("", "-2", "-3"):
                await create_event(
                    session,
                    slug=f"busy-event{suffix}",
                    display_name=f"Existing Event {suffix or 'base'}",
                )

        async with _client() as c:
            response = await c.post(
                "/admin/setup",
                data={"display_name": "Busy Event"},
                cookies=admin_cookie,
                follow_redirects=False,
            )

        assert response.status_code == 303
        async with get_session() as session:
            event = await session.scalar(select(Event).where(Event.display_name == "Busy Event"))

        assert event is not None
        assert event.slug == "busy-event-4"

    @pytest.mark.anyio
    async def test_setup_avoids_slug_held_by_soft_deleted_event(self, admin_cookie, allow_event_creation):
        from portal.database import create_event
        from portal.models import Event

        async with get_session() as session:
            deleted_event = await create_event(session, slug="reused-event", display_name="Old Event")
            deleted_event.deleted_at = datetime.now(timezone.utc)

        async with _client() as c:
            response = await c.post(
                "/admin/setup",
                data={"display_name": "Reused Event"},
                cookies=admin_cookie,
                follow_redirects=False,
            )

        assert response.status_code == 303
        async with get_session() as session:
            event = await session.scalar(select(Event).where(Event.display_name == "Reused Event"))

        assert event is not None
        assert event.slug == "reused-event-2"

    @pytest.mark.anyio
    async def test_setup_stops_after_bounded_generated_slug_collisions(self, admin_cookie, monkeypatch):
        import portal.database
        import portal.rate_limit
        from portal.database import create_event
        from portal.models import Event

        monkeypatch.setattr(portal.rate_limit, "_rates", {})
        async with get_session() as session:
            for attempt in range(1, 101):
                slug = "exhaust" if attempt == 1 else f"exhaust-{attempt}"
                await create_event(session, slug=slug, display_name=f"Existing {attempt}")

        availability_queries = []

        def record_availability_query(
            _connection,
            _cursor,
            statement,
            _parameters,
            _context,
            _executemany,
        ):
            normalized = " ".join(statement.lower().split())
            if (
                "from events where events.slug" in normalized
                and (
                    normalized.startswith("select events.slug ")
                    or normalized.startswith("select events.id ")
                )
            ):
                availability_queries.append(normalized)

        engine = portal.database._engine
        sa.event.listen(engine.sync_engine, "before_cursor_execute", record_availability_query)
        try:
            async with _client() as c:
                for attempt in range(12):
                    response = await c.post(
                        "/admin/setup",
                        data={"display_name": "Exhaust"},
                        cookies=admin_cookie,
                        follow_redirects=False,
                    )
                    assert response.status_code == 400
                    assert "Could not generate an available URL slug" in response.text
                    assert len(availability_queries) == attempt + 1

                exhausted_query_count = len(availability_queries)
                assert exhausted_query_count == 12

                for attempt in range(1, 11):
                    response = await c.post(
                        "/admin/setup",
                        data={"display_name": f"Valid Event {attempt}"},
                        cookies=admin_cookie,
                        follow_redirects=False,
                    )
                    assert response.status_code == 303

                response = await c.post(
                    "/admin/setup",
                    data={"display_name": "Valid Event 11"},
                    cookies=admin_cookie,
                    follow_redirects=False,
                )
                assert response.status_code == 429
                assert "Rate limit exceeded" in response.text
        finally:
            sa.event.remove(engine.sync_engine, "before_cursor_execute", record_availability_query)

        assert len(availability_queries) == exhausted_query_count + 11
        assert all("events.slug in" in query for query in availability_queries)
        async with get_session() as session:
            event_count = await session.scalar(select(func.count()).select_from(Event))
            unintended = await session.scalar(select(Event.id).where(Event.display_name == "Exhaust"))

        assert event_count == 110
        assert unintended is None

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("manual_slug", "error"),
        [
            ("a" * 65, "Event slug must not exceed 64 characters (got 65)."),
            ("bad slug", "Event slug must contain only lowercase alphanumeric characters and hyphens"),
        ],
    )
    async def test_setup_shows_specific_manual_slug_validation_error(self, admin_cookie, manual_slug, error):
        async with _client() as c:
            response = await c.post(
                "/admin/setup",
                data={"display_name": "Manual Event", "slug": manual_slug},
                cookies=admin_cookie,
                follow_redirects=False,
            )

        assert response.status_code == 400
        assert error in response.text
        assert 'class="create-panel" open' in response.text
        assert 'value="Manual Event"' in response.text
        assert f'value="{manual_slug}"' in response.text

    @pytest.mark.anyio
    async def test_setup_keeps_duplicate_manual_slug_and_explains_conflict(self, admin_cookie):
        from portal.database import create_event

        async with get_session() as session:
            await create_event(session, slug="manual-event", display_name="Existing Event")

        async with _client() as c:
            response = await c.post(
                "/admin/setup",
                data={"display_name": "Manual Event", "slug": "Manual-Event"},
                cookies=admin_cookie,
                follow_redirects=False,
            )

        assert response.status_code == 400
        assert "An event with the slug" in response.text
        assert "already exists." in response.text
        assert 'class="create-panel" open' in response.text
        assert 'value="manual-event"' in response.text

    @pytest.mark.anyio
    async def test_setup_preserves_a_valid_manual_slug(self, admin_cookie, allow_event_creation):
        from portal.models import Event

        async with _client() as c:
            response = await c.post(
                "/admin/setup",
                data={"display_name": "Manual Event", "slug": "chosen-slug"},
                cookies=admin_cookie,
                follow_redirects=False,
            )

        assert response.status_code == 303
        assert response.headers["location"].endswith("/setup/rooms")
        async with get_session() as session:
            event = await session.scalar(select(Event).where(Event.display_name == "Manual Event"))

        assert event is not None
        assert event.slug == "chosen-slug"

    @pytest.mark.anyio
    async def test_event_detail(self, admin_cookie, seed_event):
        event, _, _ = seed_event
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"TestCon 2026" in resp.content
        assert b"Main Hall" in resp.content

    @pytest.mark.anyio
    async def test_event_api_key_popups_are_labelled_dialogs(self, admin_cookie, seed_event):
        # A div never matches the dialog-only :not([open]) rule in admin.css, so these must be dialogs (#1243).
        event, _, _ = seed_event
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/", cookies=admin_cookie)
        assert resp.status_code == 200
        for dialog_id, title in (
            ("api-key-modal", "Generate API Key"),
            ("api-key-success-modal", "API Key Generated"),
            ("api-key-revoke-modal", "Revoke API Key"),
        ):
            tag = re.search(rf'<(\w+) id="{dialog_id}"[^>]*>', resp.text)
            assert tag is not None and tag.group(1) == "dialog", dialog_id
            assert " hidden" not in tag.group(0) and " open" not in tag.group(0)
            label = re.search(r'aria-labelledby="([^"]+)"', tag.group(0))
            assert label is not None, dialog_id
            assert re.search(rf'id="{label.group(1)}"[^>]*>{title}<', resp.text), dialog_id
        assert 'aria-describedby="api-key-revoke-message"' in resp.text

    @pytest.mark.anyio
    async def test_api_settings_update_and_clear_keys(self, admin_cookie, seed_event):
        from portal.crypto import decrypt_val
        from portal.database import get_event_by_id, get_session

        event, _, _ = seed_event
        keys = {
            "openai_api_key": " openai-secret ",
            "deepgram_api_key": "deepgram-secret",
            "nvidia_api_key": "nvidia-secret",
            "elevenlabs_api_key": "elevenlabs-secret",
            "translation_openai_api_key": "translation-openai-secret",
            "openrouter_api_key": "openrouter-secret",
            "gemini_api_key": "gemini-secret",
            "anthropic_api_key": "anthropic-secret",
            "groq_api_key": "groq-secret",
        }
        async with _client() as c:
            response = await c.post(
                f"/admin/events/{event.id}/api-settings",
                cookies=admin_cookie,
                data={"transcription_api_enabled": "1", **keys},
                follow_redirects=False,
            )
        assert response.status_code == 303

        async with get_session() as session:
            updated = await get_event_by_id(session, event.id)
            assert updated is not None
            assert updated.transcription_api_enabled is True
            for form_name, expected in keys.items():
                attribute = f"encrypted_{form_name}"
                assert decrypt_val(getattr(updated, attribute)) == expected.strip()

        async with _client() as c:
            response = await c.post(
                f"/admin/events/{event.id}/api-settings",
                cookies=admin_cookie,
                data={
                    "openai_api_key": "replacement",
                    "clear_openai_api_key": "1",
                    "deepgram_api_key": "   ",
                },
                follow_redirects=False,
            )
        assert response.status_code == 303

        async with get_session() as session:
            updated = await get_event_by_id(session, event.id)
            assert updated is not None
            assert updated.encrypted_openai_api_key is None
            assert decrypt_val(updated.encrypted_deepgram_api_key) == "deepgram-secret"

    @pytest.mark.anyio
    async def test_event_detail_shows_booth_links(self, admin_cookie, seed_event):
        event, _, _ = seed_event
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/", cookies=admin_cookie)
        assert b"/interpreter/testcon/1/en" in resp.content

    @pytest.mark.anyio
    async def test_event_detail_groups_booths_by_room(self, admin_cookie, seed_event):
        """With two rooms sharing a language, each booth row must say which room it is in."""
        event, main_hall, _ = seed_event
        from portal.database import create_booth, create_room, get_session

        async with get_session() as s:
            workshop = await create_room(s, event_id=event.id, display_name="Workshop B")
            await create_booth(s, event_id=event.id, room_id=main_hall.id, language_code="de", language_name="Deutsch")
            await create_booth(s, event_id=event.id, room_id=workshop.id, language_code="de", language_name="Deutsch")
            await create_booth(s, event_id=event.id, room_id=workshop.id, language_code="en", language_name="English")

        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/", cookies=admin_cookie)
        assert resp.status_code == 200
        html = resp.text
        assert "<th>Room</th>" in html
        assert html.count("<td>Main Hall</td>") == 2
        assert html.count("<td>Workshop B</td>") == 2
        # Rows follow the Rooms list order, then language within a room.
        rows = [
            f"/interpreter/testcon/{main_hall.id}/de",
            f"/interpreter/testcon/{main_hall.id}/en",
            f"/interpreter/testcon/{workshop.id}/de",
            f"/interpreter/testcon/{workshop.id}/en",
        ]
        positions = [html.index(f'href="{row}"') for row in rows]
        assert positions == sorted(positions)

    @pytest.mark.anyio
    async def test_delete_event(self, admin_cookie, seed_event):
        event, _, _ = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/delete",
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303
        # Verify deleted
        async with _client() as c:
            resp = await c.get("/admin/events/", cookies=admin_cookie)
        assert b"testcon" not in resp.content

    @pytest.mark.anyio
    async def test_delete_event_with_a_relay_booth(self, admin_cookie, seed_event):
        """Relay Settings sets rooms.relay_booth_id; the event must still be deletable."""
        event, room, booth = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/edit",
                data={"form_section": "relay", "relay_booth_id": str(booth.id)},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            assert resp.status_code == 303

        # 303 alone does not prove the relay was stored, and without it stored
        # this test would delete an ordinary event and miss the FK cycle.
        from portal.database import get_room_by_id, get_session

        async with get_session() as s:
            assert (await get_room_by_id(s, room.id)).relay_booth_id == booth.id

        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/delete",
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with _client() as c:
            resp = await c.get("/admin/events/", cookies=admin_cookie)
        assert b"testcon" not in resp.content

    @pytest.mark.anyio
    async def test_delete_event_rejects_a_room_coordinator(self, admin_cookie, seed_event):
        """require_owner_or_coordinator admits a room_coordinator for the whole event, and deleting one
        now destroys transcripts and OAuth grant state. Match the API-key routes and
        require an event owner."""
        from portal.auth import create_user_token
        from portal.database import create_room, create_user, get_session
        from portal.models import RoomMembership

        event, room, _ = seed_event
        async with get_session() as s:
            side = await create_room(s, event_id=event.id, display_name="Side Room")
            carol = await create_user(s, email="carol@example.com", display_name="Carol")
            s.add(RoomMembership(user_id=carol.id, room_id=side.id, role="room_coordinator"))
            carol_id = carol.id

        cookie = {"user_token": create_user_token(user_id=carol_id, email="carol@example.com")}
        async with _client() as c:
            # she really is a coordinator: her own room's page is allowed
            allowed = await c.get(f"/admin/events/{event.id}/rooms/{side.id}/", cookies=cookie)
            resp = await c.post(f"/admin/events/{event.id}/delete", cookies=cookie, follow_redirects=False)
        assert allowed.status_code == 200, "fixture is wrong; she is not a coordinator"
        assert resp.status_code == 403

        from portal.database import get_event_by_id

        async with get_session() as s:
            assert await get_event_by_id(s, event.id) is not None

    @pytest.mark.anyio
    async def test_delete_event_allows_an_event_owner(self, seed_event):
        """The tightened guard must still admit the event's own owner."""
        from portal.auth import create_user_token
        from portal.database import create_user, get_event_by_id, get_session
        from portal.models import EventMembership

        event, _, _ = seed_event
        async with get_session() as s:
            owner = await create_user(s, email="owner@example.com", display_name="Owner")
            s.add(EventMembership(user_id=owner.id, event_id=event.id, role="event_owner"))
            owner_id = owner.id

        cookie = {"user_token": create_user_token(user_id=owner_id, email="owner@example.com")}
        async with _client() as c:
            legacy = await c.post(f"/admin/events/{event.id}/delete", cookies=cookie, follow_redirects=False)
            assert legacy.status_code == 307
            assert legacy.headers["location"] == f"/workspace/events/{event.id}/delete"
            resp = await c.post(legacy.headers["location"], cookies=cookie, follow_redirects=False)
        assert resp.status_code == 303
        async with get_session() as s:
            assert await get_event_by_id(s, event.id) is None

    @pytest.mark.anyio
    async def test_event_not_found(self, admin_cookie):
        async with _client() as c:
            resp = await c.get("/admin/events/99999/", cookies=admin_cookie)
        assert resp.status_code == 404

    @pytest.mark.anyio
    async def test_delete_event_not_found(self, admin_cookie):
        async with _client() as c:
            resp = await c.post(
                "/admin/events/99999/delete",
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Event not found."

    @pytest.mark.anyio
    async def test_delete_event_database_error(self, admin_cookie, seed_event, monkeypatch):
        from sqlalchemy.exc import SQLAlchemyError

        from portal.database import delete_event as real_delete_event

        event, _, _ = seed_event

        async def mock_delete_event(session, event_id):
            async def fail_flush():
                raise SQLAlchemyError("Simulated DB failure")

            monkeypatch.setattr(session, "flush", fail_flush)
            return await real_delete_event(session, event_id)

        monkeypatch.setattr("portal.routers.admin.delete_event", mock_delete_event)

        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/delete",
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/admin/events/?error=delete_failed"

        # Verify redirect page renders error message and event was not deleted
        import re

        async with _client() as c:
            resp = await c.get("/admin/events/?error=delete_failed", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"Failed to delete event" in resp.content
        assert b"The event was not deleted." in resp.content
        assert b"testcon" in resp.content
        assert not re.search(rb"\sstyle\s*=", resp.content, re.IGNORECASE)


# ---------------------------------------------------------------------------
# Room CRUD
# ---------------------------------------------------------------------------


class TestBreadcrumbs:
    @pytest.mark.anyio
    @pytest.mark.parametrize("path", ["/admin/events/"])
    async def test_breadcrumb_marks_current_page_and_uses_slash_separator(self, admin_cookie, path):
        async with _client() as c:
            resp = await c.get(path, cookies=admin_cookie)
        assert resp.status_code == 200
        start = resp.text.index('<nav class="breadcrumb">')
        nav = resp.text[start : resp.text.index("</nav>", start)]
        assert 'class="breadcrumb-current" aria-current="page"' in nav
        assert "›" not in nav
        assert "<span>/</span>" in nav


class TestRoomCRUD:
    @pytest.mark.anyio
    async def test_room_list(self, admin_cookie, seed_event):
        event, _, _ = seed_event
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/rooms/", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"Main Hall" in resp.content

    @pytest.mark.anyio
    async def test_room_list_search(self, admin_cookie, seed_event):
        event, _, _ = seed_event
        # Create an additional room to test search filtering
        async with _client() as c:
            await c.post(
                f"/admin/events/{event.id}/rooms/",
                data={"display_name": "Workshop Room"},
                cookies=admin_cookie,
                follow_redirects=False,
            )

        # Search for "Workshop" -> should return "Workshop Room" link and hide "Main Hall" link
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/rooms/?search=workshop", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b">Workshop Room</a>" in resp.content
        assert b">Main Hall</a>" not in resp.content

        # Search for non-existent room -> empty state message
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/rooms/?search=NonExistent", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"No rooms match search" in resp.content

        # Searching for literal "%" or "_" when no room names contain them should return empty match, not all rooms
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/rooms/?search=%25", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"No rooms match search" in resp.content

        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/rooms/?search=_", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b"No rooms match search" in resp.content

        # Create a room with display_name containing a literal backslash
        async with _client() as c:
            await c.post(
                f"/admin/events/{event.id}/rooms/",
                data={"display_name": "Backslash \\ Room"},
                cookies=admin_cookie,
                follow_redirects=False,
            )

        # Search using the URL-encoded backslash
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/rooms/?search=%5C", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b">Backslash \\ Room</a>" in resp.content

        # Whitespace-only search query should be ignored and render all rooms without active search state
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/rooms/?search=%20%20", cookies=admin_cookie)
        assert resp.status_code == 200
        assert b">Main Hall</a>" in resp.content
        assert b">Workshop Room</a>" in resp.content
        assert b"No rooms match search" not in resp.content

    @pytest.mark.anyio
    async def test_room_list_paginates_past_100_rooms_and_preserves_search(self, admin_cookie, seed_event):
        from datetime import timedelta

        from portal.database import create_room, get_session
        from portal.models import utc_now

        event, _, _ = seed_event
        base = utc_now() - timedelta(minutes=5)
        async with get_session() as session:
            for index in range(1, 102):
                room = await create_room(session, event_id=event.id, display_name=f"Hall {index:03d}")
                room.created_at = base + timedelta(seconds=index)
            extra = await create_room(session, event_id=event.id, display_name="Workshop")
            extra.created_at = base + timedelta(seconds=102)
            for index in range(1, 21):
                room = await create_room(
                    session, event_id=event.id, display_name=f"Auditorium {index:03d}"
                )
                room.created_at = base + timedelta(seconds=102 + index)

        async with _client() as c:
            # 123 total rooms (including 20 auditoriums) -> 7 pages at limit=20
            page1 = await c.get(f"/admin/events/{event.id}/rooms/", cookies=admin_cookie)
            assert page1.status_code == 200
            assert 'aria-label="Page 1 of 7"' in page1.text
            assert 'of 7</span>' in page1.text
            assert "Hall 001" in page1.text
            assert "Hall 101" not in page1.text
            assert 'href="?page=2"' in page1.text
            assert 'href="?page=7" class="btn btn-sm pagination-btn" aria-label="Last page"' in page1.text
            assert 'name="page"' in page1.text and 'max="7"' in page1.text and 'value="1"' in page1.text

            page6 = await c.get(f"/admin/events/{event.id}/rooms/", params={"page": 6}, cookies=admin_cookie)
            assert page6.status_code == 200
            assert "Hall 101" in page6.text
            assert "Hall 001" not in page6.text
            assert 'aria-label="Page 6 of 7"' in page6.text
            assert 'href="?page=1" class="btn btn-sm pagination-btn" aria-label="First page"' in page6.text

            # Search matching >100 rooms ("Hall") paginates and preserves query in links and jump form
            search_p1 = await c.get(
                f"/admin/events/{event.id}/rooms/", params={"search": "Hall"}, cookies=admin_cookie
            )
            assert search_p1.status_code == 200
            assert 'aria-label="Page 1 of 6"' in search_p1.text
            assert 'max="6"' in search_p1.text
            assert 'href="?page=2&amp;search=Hall"' in search_p1.text
            assert (
                'href="?page=6&amp;search=Hall" class="btn btn-sm pagination-btn" aria-label="Last page"'
                in search_p1.text
            )
            assert '<input type="hidden" name="search" value="Hall" />' in search_p1.text

            search_p6 = await c.get(
                f"/admin/events/{event.id}/rooms/", params={"search": "Hall", "page": 6}, cookies=admin_cookie
            )
            assert search_p6.status_code == 200
            assert "Hall 101" in search_p6.text
            assert "Workshop" not in search_p6.text

            clamped = await c.get(
                f"/admin/events/{event.id}/rooms/", params={"search": "Hall", "page": 99}, cookies=admin_cookie
            )
            assert clamped.status_code == 200
            assert "Page 99 is out of range. Showing page 6." in clamped.text
            assert 'href="?page=6&amp;search=Hall">View page 6</a>' in clamped.text
            assert "Hall 101" in clamped.text

    @pytest.mark.anyio
    async def test_setup_rooms_paginates_past_100_rooms(self, admin_cookie, seed_event):
        from datetime import timedelta

        from portal.database import create_room, get_session
        from portal.models import utc_now

        event, _, _ = seed_event
        base = utc_now() - timedelta(minutes=5)
        async with get_session() as session:
            for index in range(1, 102):
                room = await create_room(session, event_id=event.id, display_name=f"Hall {index:03d}")
                room.created_at = base + timedelta(seconds=index)

        async with _client() as c:
            # 102 total rooms (Main Hall + Hall 001..101) -> 6 pages at limit=20
            page1 = await c.get(f"/admin/events/{event.id}/setup/rooms", cookies=admin_cookie)
            assert page1.status_code == 200
            assert 'aria-label="Page 1 of 6"' in page1.text
            assert "Hall 001" in page1.text
            assert "Hall 101" not in page1.text
            assert 'href="?page=2"' in page1.text

            page6 = await c.get(
                f"/admin/events/{event.id}/setup/rooms", params={"page": 6}, cookies=admin_cookie
            )
            assert page6.status_code == 200
            assert "Hall 101" in page6.text
            assert "Hall 001" not in page6.text
            assert 'aria-label="Page 6 of 6"' in page6.text

            clamped = await c.get(
                f"/admin/events/{event.id}/setup/rooms", params={"page": 99}, cookies=admin_cookie
            )
            assert clamped.status_code == 200
            assert "Page 99 is out of range. Showing page 6." in clamped.text
            assert "Hall 101" in clamped.text

    @pytest.mark.anyio
    async def test_create_room(self, admin_cookie, seed_event):
        event, _, _ = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/",
                data={"display_name": "Track B"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with _client() as c:
            resp = await c.get(f"/admin/events/{event.id}/rooms/", cookies=admin_cookie)
        assert b"Track B" in resp.content

    @pytest.mark.anyio
    async def test_room_detail(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/",
                cookies=admin_cookie,
            )
        assert resp.status_code == 200
        assert b"Main Hall" in resp.content
        assert b"English" in resp.content

    @pytest.mark.anyio
    async def test_room_detail_shows_interpreter_urls(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/",
                cookies=admin_cookie,
            )
        assert b"/interpreter/testcon/1/en" in resp.content
        assert b"/listener/testcon" in resp.content

    @pytest.mark.anyio
    async def test_room_detail_shows_audio_delay_setting(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/",
                cookies=admin_cookie,
            )
        assert resp.status_code == 200
        assert b"Listener delay (milliseconds)" in resp.content
        assert b'name="audio_delay_ms"' in resp.content

    @pytest.mark.anyio
    async def test_update_room_ai_interpretation_settings(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/edit",
                data={
                    "form_section": "translation",
                    "floor_translation_provider": "openai",
                    "floor_translation_model": "gpt-4o-mini",
                    "floor_ai_interpreter_persona": "Technical conference interpreter",
                    "floor_ai_interpretation_style": "Formal and concise",
                    "floor_ai_vocabulary_enabled": "on",
                },
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303

        from portal.database import get_room_by_id, get_session

        async with get_session() as session:
            updated = await get_room_by_id(session, room.id)
            assert updated.floor_ai_interpreter_persona == "Technical conference interpreter"
            assert updated.floor_ai_interpretation_style == "Formal and concise"
            assert updated.floor_ai_vocabulary_enabled is True

    @pytest.mark.anyio
    async def test_save_local_translation_settings_with_csrf(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        from portal.database import get_room_by_id, get_session

        async with _client() as c:
            cookies, csrf_token = await _admin_csrf(c, admin_cookie)
            headers = {"X-CSRF-Token": csrf_token}
            response = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/edit",
                data={
                    "form_section": "translation",
                    "floor_translation_enabled": "on",
                    "floor_translation_provider": "local",
                    "floor_translation_model": "nllb-200-distilled-600M",
                },
                cookies=cookies,
                headers=headers,
                follow_redirects=False,
            )

        assert response.status_code == 303

        async with get_session() as session:
            updated = await get_room_by_id(session, room.id)
            assert updated.floor_translation_enabled is True
            assert updated.floor_translation_provider == "local"
            assert updated.floor_translation_model == "nllb-200-distilled-600M"

    @pytest.mark.anyio
    async def test_save_supertonic_settings_with_csrf(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        from portal.database import get_room_by_id, get_session

        async with _client() as c:
            cookies, csrf_token = await _admin_csrf(c, admin_cookie)
            headers = {"X-CSRF-Token": csrf_token}
            response = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/edit",
                data={
                    "form_section": "tts",
                    "floor_tts_enabled": "on",
                    "floor_tts_provider": "supertonic",
                    "floor_tts_voice": "F1",
                },
                cookies=cookies,
                headers=headers,
                follow_redirects=False,
            )

        assert response.status_code == 303

        async with get_session() as session:
            updated = await get_room_by_id(session, room.id)
            assert updated.floor_tts_enabled is True
            assert updated.floor_tts_provider == "supertonic"
            assert updated.floor_tts_voice == "F1"

    @pytest.mark.anyio
    async def test_event_glossary_workspace_access_and_csrf(self, room_scope_events):
        scope = room_scope_events
        page = f"/workspace/events/{scope['event_a']}/ai-vocabulary"
        other = f"/workspace/events/{scope['event_b']}/ai-vocabulary"
        owner = scope["owner_cookie"]
        async with _raw_client() as http:
            for action in ("upload", "delete"):
                assert (await http.post(f"{page}/{action}", cookies=owner)).status_code == 403
        async with _client() as http:
            dashboard = await http.get(f"/workspace/events/{scope['event_a']}/", cookies=owner)
            assert f"href='{page}/'" in dashboard.text
            for url, cookie in ((other, owner), (page, scope["coordinator_cookie"])):
                for action in ("", "export"):
                    assert (await http.get(f"{url}/{action}", cookies=cookie)).status_code == 403
                for action in ("upload", "delete"):
                    assert (await http.post(f"{url}/{action}", cookies=cookie)).status_code == 403
            result = await http.post(
                f"{page}/upload",
                cookies=owner,
                files={"vocabulary_file": ("terms.csv", "source_term,target_language,target_term\nWebRTC,all,WebRTC\n")},
            )
            assert result.status_code == 303
            assert result.headers["location"].startswith(f"{page}/?")
            html = (await http.get(result.headers["location"], cookies=owner)).text
            assert f'action="{page}/delete"' in html and "WebRTC" in html
            assert "WebRTC" in (await http.get(f"{page}/export", cookies=owner)).text
            result = await http.post(f"{page}/delete", cookies=owner, data={"entry_id": "all"})
            assert result.status_code == 303 and result.headers["location"] == f"{page}/"

    @pytest.mark.anyio
    async def test_event_and_room_glossaries_edit_only_their_own_rows(self, admin_cookie, seed_event):
        from portal.database import create_event
        from portal.models import AIVocabularyEntry

        event, room, booth = seed_event
        event_page = f"/admin/events/{event.id}/ai-vocabulary"
        room_page = f"/admin/events/{event.id}/rooms/{room.id}/ai-vocabulary"
        async with get_session() as session:
            other = await create_event(session, slug="other", display_name="Other")
            for event_id, room_id, booth_id, term in (
                (other.id, None, None, "OtherEvent"),
                (event.id, room.id, booth.id, "BoothOnly"),
                (event.id, None, booth.id, "IndependentBooth"),
                (event.id, room.id, None, "RoomOnly"),
            ):
                session.add(
                    AIVocabularyEntry(
                        event_id=event_id, room_id=room_id, booth_id=booth_id, source_term=term, target_term=term
                    )
                )

        async with _client() as http:

            async def upload(url, rows, mode="append"):
                csv = "source_term,target_language,target_term\n" + rows
                result = await http.post(
                    url,
                    cookies=admin_cookie,
                    data={"import_mode": mode},
                    files={"vocabulary_file": ("terms.csv", csv, "text/csv")},
                )
                assert result.status_code == 303
                return (await http.get(result.headers["location"], cookies=admin_cookie)).text

            html = await upload(f"{event_page}/upload?room_id={room.id}", "RoomOnly,all,Shared\nEventOnly,de,Event\n")
            assert "Added 2 terms" in html
            assert f'action="{event_page}/upload"' in html
            assert "EventOnly" in html and "BoothOnly" not in html and "OtherEvent" not in html
            html = await upload(f"{event_page}/upload", "EventOnly,de,Duplicate\nNewTerm,en,New\n")
            assert "Added 1 term" in html and "Existing duplicate" in html
            exported = await http.get(f"{event_page}/export?room_id={room.id}", cookies=admin_cookie)
            assert f"event-{event.id}-ai-vocabulary.csv" in exported.headers["content-disposition"]
            assert "NewTerm" in exported.text and "EventOnly" in exported.text
            assert "BoothOnly" not in exported.text and "IndependentBooth" not in exported.text
            assert "OtherEvent" not in exported.text
            room_export = await http.get(f"{room_page}/export", cookies=admin_cookie)
            assert "RoomOnly" in room_export.text and "BoothOnly" not in room_export.text
            assert "EventOnly" not in room_export.text
            async with get_session() as session:
                ids = dict(
                    (
                        await session.execute(
                            select(AIVocabularyEntry.source_term, AIVocabularyEntry.id).where(
                                AIVocabularyEntry.room_id.is_(None)
                            )
                        )
                    ).all()
                )
            for page, entry in ((event_page, "OtherEvent"), (room_page, "EventOnly"), (event_page, "NewTerm")):
                result = await http.post(f"{page}/delete", cookies=admin_cookie, data={"entry_id": ids[entry]})
                assert result.status_code == 303
            html = (await http.get(f"{event_page}/", cookies=admin_cookie)).text
            assert "EventOnly" in html and "NewTerm" not in html
            html = await upload(f"{event_page}/upload", "BadTerm,de,\n", "replace")
            assert "EventOnly" in html and "Some rows were skipped" in html
            html = await upload(f"{event_page}/upload", "Replacement,de,Test\n", "replace")
            assert "Replacement" in html and "EventOnly" not in html
            assert "RoomOnly" in (await http.get(f"{room_page}/export", cookies=admin_cookie)).text
            await upload(f"{room_page}/upload", "Replacement,de,Local\n", "replace")
            result = await http.post(
                f"{event_page}/delete?room_id={room.id}", cookies=admin_cookie, data={"entry_id": "all"}
            )
            assert result.status_code == 303
            assert "Local" in (await http.get(f"{room_page}/export", cookies=admin_cookie)).text
            result = await http.post(f"{room_page}/delete", cookies=admin_cookie, data={"entry_id": "all"})
            assert result.status_code == 303

        async with get_session() as session:
            assert set(await session.scalars(select(AIVocabularyEntry.source_term))) == {
                "OtherEvent",
                "BoothOnly",
                "IndependentBooth",
            }

    @pytest.mark.anyio
    async def test_room_vocabulary_upload_preview_and_export(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        from portal.database import get_room_by_id, get_session

        # The glossary is part of the AI settings, shown when the room uses AI translation.
        async with get_session() as session:
            ai_room = await get_room_by_id(session, room.id)
            ai_room.floor_transcription_enabled = True
            ai_room.floor_translation_enabled = True
        csv_content = (
            "source_term,target_language,target_term,description,case_sensitive,match_type,priority\n"
            "Voxbento,all,Voxbento,Product name,true,exact,100\n"
            "WebRTC,de,WebRTC,Protocol,false,phrase,90\n"
            "US,de,US,Country,true,exact,80\n"
            "us,de,uns,Pronoun,true,exact,70\n"
        )
        async with _client() as c:
            upload = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/ai-vocabulary/upload",
                data={"import_mode": "append"},
                files={"vocabulary_file": ("glossary.csv", csv_content, "text/csv")},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            assert upload.status_code == 303
            assert "vocab_imported=4" in upload.headers["location"]

            page = await c.get(upload.headers["location"], cookies=admin_cookie)
            assert page.status_code == 200
            assert b"Added 4 terms" in page.content
            assert b"Voxbento" in page.content
            assert b"WebRTC" in page.content

            overlapping_upload = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/ai-vocabulary/upload",
                data={"import_mode": "append"},
                files={
                    "vocabulary_file": (
                        "overlap.csv",
                        "source_term,target_language,target_term,case_sensitive\nuS,de,wir,false\n",
                        "text/csv",
                    )
                },
                cookies=admin_cookie,
                follow_redirects=False,
            )
            assert overlapping_upload.status_code == 303
            assert "vocab_imported=0" in overlapping_upload.headers["location"]
            assert "Existing+duplicate" in overlapping_upload.headers["location"]

            export = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/ai-vocabulary/export",
                cookies=admin_cookie,
            )
        assert export.status_code == 200
        assert export.headers["content-type"].startswith("text/csv")
        assert export.content.startswith(b"\xef\xbb\xbf"), "spreadsheet apps need the BOM to read UTF-8 terms"
        assert "Voxbento,all,Voxbento" in export.text
        assert "US,de,US" in export.text
        assert "us,de,uns" in export.text

    @pytest.mark.anyio
    async def test_room_vocabulary_upload_rejects_cross_event_room(self, admin_cookie, seed_event):
        """A room belonging to a different event must not accept this event's vocabulary."""
        from portal.database import create_event, create_room, get_session

        event, _, _ = seed_event
        async with get_session() as s:
            other_event = await create_event(s, slug="othercon", display_name="OtherCon")
            other_room = await create_room(s, event_id=other_event.id, display_name="Other Hall")

        async with _client() as c:
            upload = await c.post(
                f"/admin/events/{event.id}/rooms/{other_room.id}/ai-vocabulary/upload",
                data={"import_mode": "append"},
                files={
                    "vocabulary_file": (
                        "x.csv",
                        "source_term,target_language,target_term\nVoxbento,all,Voxbento\n",
                        "text/csv",
                    )
                },
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert upload.status_code == 404

    @pytest.mark.anyio
    async def test_vocabulary_export_delete_reject_cross_event_room(self, admin_cookie, seed_event):
        """Export and delete must 404 for a room belonging to another event."""
        from portal.database import create_event, create_room, get_session

        event, _, _ = seed_event
        async with get_session() as s:
            other_event = await create_event(s, slug="xcon", display_name="XCon")
            other_room = await create_room(s, event_id=other_event.id, display_name="X Hall")

        async with _client() as c:
            export = await c.get(
                f"/admin/events/{event.id}/rooms/{other_room.id}/ai-vocabulary/export",
                cookies=admin_cookie,
            )
            delete = await c.post(
                f"/admin/events/{event.id}/rooms/{other_room.id}/ai-vocabulary/delete",
                data={"entry_id": "all"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert export.status_code == 404
        assert delete.status_code == 404

    @pytest.mark.anyio
    async def test_validate_vocabulary_scope_enforces_hierarchy(self, seed_event):
        """The scope validator rejects a booth that belongs to another room/event."""
        from portal.database import create_booth, create_event, create_room, get_session
        from portal.translations.vocabulary import VocabularyScopeError, validate_vocabulary_scope

        event, room, booth = seed_event
        async with get_session() as s:
            other_event = await create_event(s, slug="othercon2", display_name="OtherCon2")
            other_room = await create_room(s, event_id=other_event.id, display_name="Other Hall")
            other_booth = await create_booth(
                s, event_id=other_event.id, room_id=other_room.id, language_code="fr", language_name="French"
            )

        async with get_session() as s:
            await validate_vocabulary_scope(s, event.id, room_id=room.id, booth_id=booth.id)
            with pytest.raises(VocabularyScopeError):
                await validate_vocabulary_scope(s, event.id, room_id=other_room.id)
            with pytest.raises(VocabularyScopeError):
                await validate_vocabulary_scope(s, event.id, room_id=room.id, booth_id=other_booth.id)

    @pytest.mark.anyio
    async def test_room_vocabulary_upload_reports_invalid_rows(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        csv_content = "source_term,target_language,target_term,match_type\nBad,de,Term,regex\n"
        async with _client() as c:
            upload = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/ai-vocabulary/upload",
                files={"vocabulary_file": ("glossary.csv", csv_content, "text/csv")},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert upload.status_code == 303
        assert "vocab_imported=0" in upload.headers["location"]
        assert "unsupported+match_type" in upload.headers["location"]

    @pytest.mark.anyio
    async def test_update_room_audio_delay(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/edit",
                data={
                    "display_name": "Main Hall",
                    "jitsi_url": "",
                    "relay_booth_id": "none",
                    "audio_delay_ms": "2500",
                },
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303

        from portal.database import get_room_by_id, get_session

        async with get_session() as s:
            updated = await get_room_by_id(s, room.id)
            assert updated is not None
            assert updated.audio_delay_ms == 2500

    @pytest.mark.anyio
    async def test_update_room_audio_delay_rejects_out_of_range(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/edit",
                data={
                    "display_name": "Main Hall",
                    "jitsi_url": "",
                    "relay_booth_id": "none",
                    "audio_delay_ms": "10001",
                },
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 400

    @pytest.mark.anyio
    async def test_listener_page_includes_room_audio_delay(self, seed_event):
        event, room, _ = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            db_room = await s.get(type(room), room.id)
            assert db_event is not None
            assert db_room is not None
            db_event.listener_join_code = "ROOM42"
            db_room.audio_delay_ms = 5000

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}?code=ROOM42")

        assert resp.status_code == 200
        assert b'"audio_delay_ms": 5000' in resp.content

    @pytest.mark.anyio
    async def test_listener_room_audio_delay_endpoint_reflects_updates(self, seed_event):
        event, room, _ = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            db_room = await s.get(type(room), room.id)
            assert db_event is not None
            assert db_room is not None
            db_event.listener_join_code = "ROOM42"
            db_room.audio_delay_ms = 2000

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}/rooms/{room.id}/audio-delay?code=ROOM42")

        assert resp.status_code == 200
        assert resp.json() == {"audio_delay_ms": 2000}

    @pytest.mark.anyio
    async def test_subtitle_overlay_requires_join_code(self, seed_event):
        event, room, booth = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            assert db_event is not None
            db_event.listener_join_code = "ROOM42"

        path = f"/overlay/{event.slug}/{room.id}/{booth.language_code}"
        async with _client() as c:
            missing = await c.get(path)
            wrong = await c.get(f"{path}?code=NOPE")
            ok = await c.get(f"{path}?code=ROOM42&fontSize=48&position=top")
            bad_room = await c.get(f"/overlay/{event.slug}/999999/{booth.language_code}?code=ROOM42")
            bad_lang = await c.get(f"/overlay/{event.slug}/{room.id}/english?code=ROOM42")
            no_booth = await c.get(f"/overlay/{event.slug}/{room.id}/fr?code=ROOM42")
            floor_off = await c.get(f"/overlay/{event.slug}/{room.id}/floor?code=ROOM42")

        assert missing.status_code == 403
        assert wrong.status_code == 403
        assert bad_room.status_code == 404
        assert bad_lang.status_code == 404
        assert no_booth.status_code == 404
        assert floor_off.status_code == 404

        # When floor_transcription_enabled is True but provider is 'none', floor overlay returns 404
        async with get_session() as s:
            db_room = await s.get(type(room), room.id)
            assert db_room is not None
            db_room.floor_transcription_enabled = True
            db_room.floor_transcription_provider = "none"
            await s.flush()

        async with _client() as c:
            floor_none = await c.get(f"/overlay/{event.slug}/{room.id}/floor?code=ROOM42")
        assert floor_none.status_code == 404

        assert ok.status_code == 200
        assert f'data-booth-id="{event.slug}-{room.id}-{booth.language_code}"'.encode() in ok.content
        assert b'data-token="' in ok.content
        assert f"listener_code_{event.slug}" in ok.headers.get("set-cookie", "")
        assert ok.headers["content-security-policy"] == "frame-ancestors 'self'"
        assert ok.headers["cache-control"] == "no-store, private"

    @pytest.mark.anyio
    async def test_ws_captions_verifies_authorization_established_by_overlay(self, seed_event):
        import re

        from starlette.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect

        from fastapi_app import app as fastapi_app

        event, room, booth = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            assert db_event is not None
            db_event.listener_join_code = "ROOM42"

        booth_id = f"{event.slug}-{room.id}-{booth.language_code}"
        tc = TestClient(app=fastapi_app)

        # 1. Unauthenticated direct connection without authorization is rejected with 4001
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with tc.websocket_connect(f"/ws/captions/{booth_id}") as ws:
                ws.receive_text()
        assert exc_info.value.code == 4001

        # 2. Join-code-protected overlay establishes authorization and delivers token
        overlay_path = f"/overlay/{event.slug}/{room.id}/{booth.language_code}?code=ROOM42"
        async with _client() as c:
            ok = await c.get(overlay_path)
        assert ok.status_code == 200
        match = re.search(r'data-token="([^"]+)"', ok.text)
        assert match is not None
        overlay_token = match.group(1)
        assert len(overlay_token) > 0

        # 3. Connecting to captions WS with the overlay's established token succeeds
        with tc.websocket_connect(f"/ws/captions/{booth_id}?token={overlay_token}") as ws:
            ws.close()

        # 4. Connecting with listener_code cookie succeeds
        with tc.websocket_connect(f"/ws/captions/{booth_id}", cookies={f"listener_code_{event.slug}": "ROOM42"}) as ws:
            ws.close()

        # 5. Connecting with ?code=ROOM42 query param succeeds
        with tc.websocket_connect(f"/ws/captions/{booth_id}?code=ROOM42") as ws:
            ws.close()

        # 6. Connecting with wrong code is rejected with 4001
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with tc.websocket_connect(f"/ws/captions/{booth_id}?code=WRONG") as ws:
                ws.receive_text()
        assert exc_info.value.code == 4001

    @pytest.mark.anyio
    async def test_ws_captions_allows_anonymous_when_no_join_code(self, seed_event):
        from starlette.testclient import TestClient

        from fastapi_app import app as fastapi_app

        event, room, booth = seed_event
        booth_id = f"{event.slug}-{room.id}-{booth.language_code}"
        tc = TestClient(app=fastapi_app)

        # Anonymous caller is accepted when event has no join code
        with tc.websocket_connect(f"/ws/captions/{booth_id}") as ws:
            ws.close()

    @pytest.mark.anyio
    async def test_ws_captions_rate_limits_failed_join_codes(self, seed_event, monkeypatch):
        from starlette.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect

        from fastapi_app import app as fastapi_app
        from portal.database import get_session
        from portal.join_code_limit import JOIN_CODE_RATE_LIMIT, _join_code_attempts

        event, room, booth = seed_event
        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            assert db_event is not None
            db_event.listener_join_code = "ROOM42"

        booth_id = f"{event.slug}-{room.id}-{booth.language_code}"
        tc = TestClient(app=fastapi_app)
        _join_code_attempts.clear()
        try:
            codes = []
            for _ in range(JOIN_CODE_RATE_LIMIT + 1):
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    with tc.websocket_connect(f"/ws/captions/{booth_id}?code=WRONG") as ws:
                        ws.receive_text()
                codes.append(exc_info.value.code)
            assert codes[:-1] == [4001] * JOIN_CODE_RATE_LIMIT
            assert codes[-1] == 1008

            # A matching guess must not bypass the exhausted attempt budget.
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with tc.websocket_connect(f"/ws/captions/{booth_id}?code=ROOM42") as ws:
                    ws.receive_text()
            assert exc_info.value.code == 1008
            import types

            from portal import join_code_limit
            now = join_code_limit.time.monotonic()
            monkeypatch.setattr(join_code_limit, "time", types.SimpleNamespace(monotonic=lambda: now + 61))
            with tc.websocket_connect(f"/ws/captions/{booth_id}?code=ROOM42") as ws:
                ws.close()
            assert not _join_code_attempts
        finally:
            _join_code_attempts.clear()

    @pytest.mark.anyio
    async def test_ws_captions_admits_signed_in_users_checked_in_database(self, seed_event):
        from starlette.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect

        from fastapi_app import app as fastapi_app
        from portal.database import create_user, get_session

        event, room, booth = seed_event
        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            assert db_event is not None
            db_event.listener_join_code = "ROOM42"
            member = await create_user(s, email="member@example.com", display_name="Member", password_hash="x")
            gone = await create_user(
                s, email="former-admin@example.com", display_name="Former", password_hash="x", is_admin=True
            )
            gone.is_active = False

        booth_id = f"{event.slug}-{room.id}-{booth.language_code}"
        tc = TestClient(app=fastapi_app)

        # A signed-in account with no booth role gets captions, as on the listener page.
        member_token = create_user_token(user_id=member.id, email=member.email)
        with tc.websocket_connect(f"/ws/captions/{booth_id}", cookies={"user_token": member_token}) as ws:
            ws.close()

        # A deactivated account is refused even though its token still claims admin.
        gone_token = create_user_token(user_id=gone.id, email=gone.email, is_admin=True)
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with tc.websocket_connect(f"/ws/captions/{booth_id}", cookies={"user_token": gone_token}) as ws:
                ws.receive_text()
        assert exc_info.value.code == 4001

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("enabled", "provider", "expected"),
        [
            (True, "local", True),
            (True, "Local", True),
            (True, "none", False),
            (True, "NONE", False),
            (True, "", False),
            (False, "local", False),
        ],
    )
    async def test_room_has_floor_captions(self, enabled, provider, expected):
        from portal.models import Room

        room = Room(floor_transcription_enabled=enabled, floor_transcription_provider=provider)
        assert room.has_floor_captions is expected

    @pytest.mark.anyio
    async def test_event_detail_links_to_separate_caption_overlay_builder(self, admin_cookie, seed_event):
        event, room, booth = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            assert db_event is not None
            db_event.listener_join_code = "ROOM42"

        async with _client() as c:
            overview = await c.get(f"/admin/events/{event.id}/", cookies=admin_cookie)
            resp = await c.get(f"/admin/events/{event.id}/caption-overlays/", cookies=admin_cookie)

        assert overview.status_code == 200
        assert f"/admin/events/{event.id}/caption-overlays/" in overview.text
        assert "subtitle-overlay-builder" not in overview.text
        assert "js/overlay-builder.js" not in overview.text
        assert resp.status_code == 200
        assert b"id='subtitle-overlay-builder'" in resp.content
        assert f"value='{room.id}/{booth.language_code}'".encode() in resp.content
        assert b"js/overlay-builder.js" in resp.content
        assert resp.headers["cache-control"] == "no-store"

        # Floor option is absent if room provider is 'none' even if enabled
        async with get_session() as s:
            db_room = await s.get(type(room), room.id)
            assert db_room is not None
            db_room.floor_transcription_enabled = True
            db_room.floor_transcription_provider = "none"
            await s.flush()

        async with _client() as c:
            resp_none = await c.get(f"/admin/events/{event.id}/caption-overlays/", cookies=admin_cookie)
        assert f"value='{room.id}/floor'".encode() not in resp_none.content

        # Floor option appears once a valid provider is configured
        async with get_session() as s:
            db_room = await s.get(type(room), room.id)
            assert db_room is not None
            db_room.floor_transcription_provider = "local"
            await s.flush()

        async with _client() as c:
            resp_local = await c.get(f"/admin/events/{event.id}/caption-overlays/", cookies=admin_cookie)
        assert f"value='{room.id}/floor'".encode() in resp_local.content

    @pytest.mark.anyio
    async def test_subtitle_overlay_and_selector_channels_beyond_100(self, admin_cookie, seed_event):
        """Booths and rooms beyond the first 100 are selectable and valid for overlay."""
        from portal.database import create_booth, create_room, get_session

        event, _, _ = seed_event

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            assert db_event is not None
            db_event.listener_join_code = "ROOM42"

            # Create 105 rooms; the 105th room has floor transcription and a booth
            target_room = None
            target_booth = None
            for i in range(1, 106):
                r = await create_room(s, event_id=event.id, display_name=f"Overflow Room {i}")
                if i == 105:
                    r.floor_transcription_enabled = True
                    target_room = r
                    target_booth = await create_booth(
                        s,
                        event_id=event.id,
                        room_id=r.id,
                        language_code="es",
                        language_name="Spanish",
                    )
            await s.flush()

        assert target_room is not None
        assert target_booth is not None

        # 1. Overlay route validates booth and floor channel beyond 100
        booth_overlay = f"/overlay/{event.slug}/{target_room.id}/{target_booth.language_code}?code=ROOM42"
        floor_overlay = f"/overlay/{event.slug}/{target_room.id}/floor?code=ROOM42"

        async with _client() as c:
            resp_booth = await c.get(booth_overlay)
            resp_floor = await c.get(floor_overlay)
            resp_admin = await c.get(f"/admin/events/{event.id}/caption-overlays/", cookies=admin_cookie)

        assert resp_booth.status_code == 200
        assert f'data-booth-id="{event.slug}-{target_room.id}-{target_booth.language_code}"'.encode() in resp_booth.content

        assert resp_floor.status_code == 200
        assert f'data-booth-id="{event.slug}-{target_room.id}-floor"'.encode() in resp_floor.content

        # 2. Selector includes channels beyond the first 100
        assert resp_admin.status_code == 200
        assert f"value='{target_room.id}/{target_booth.language_code}'".encode() in resp_admin.content
        assert f"value='{target_room.id}/floor'".encode() in resp_admin.content

    @pytest.mark.anyio
    async def test_delete_room(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/delete",
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303

    @pytest.mark.anyio
    async def test_delete_room_rejects_cross_event_target_without_deleting_dependents(self, room_scope_events):
        from portal.database import get_room_by_id, get_session
        from portal.models import BoothMembership, DBBooth, InviteToken

        scope = room_scope_events
        async with _client() as c:
            resp = await c.post(
                f"/workspace/events/{scope['event_a']}/rooms/{scope['room_b']}/delete",
                cookies=scope["owner_cookie"],
                follow_redirects=False,
            )
        assert resp.status_code == 404
        async with get_session() as s:
            assert await get_room_by_id(s, scope["room_b"]) is not None
            assert await s.get(DBBooth, scope["booth_b"]) is not None
            assert await s.get(InviteToken, scope["invite_b"]) is not None
            assert await s.get(BoothMembership, scope["booth_membership_b"]) is not None

    @pytest.mark.anyio
    async def test_delete_room_allows_own_event_and_preserves_other_event(self, room_scope_events):
        from portal.database import get_room_by_id, get_session
        from portal.models import DBBooth

        scope = room_scope_events
        async with _client() as c:
            resp = await c.post(
                f"/workspace/events/{scope['event_a']}/rooms/{scope['room_a']}/delete",
                cookies=scope["owner_cookie"],
                follow_redirects=False,
            )
        assert resp.status_code == 303
        assert resp.headers["location"] == f"/workspace/events/{scope['event_a']}/rooms/"
        async with get_session() as s:
            assert await get_room_by_id(s, scope["room_a"]) is None
            assert await s.get(DBBooth, scope["booth_a"]) is None
            assert await get_room_by_id(s, scope["room_b"]) is not None
            assert await s.get(DBBooth, scope["booth_b"]) is not None

    @pytest.mark.anyio
    async def test_delete_room_rejects_foreign_event_owner(self, room_scope_events):
        from portal.database import get_room_by_id, get_session

        scope = room_scope_events
        async with _client() as c:
            resp = await c.post(
                f"/workspace/events/{scope['event_b']}/rooms/{scope['room_b']}/delete",
                cookies=scope["owner_cookie"],
                follow_redirects=False,
            )
        assert resp.status_code == 403
        async with get_session() as s:
            assert await get_room_by_id(s, scope["room_b"]) is not None

    @pytest.mark.anyio
    async def test_delete_room_returns_404_for_nonexistent_room(self, room_scope_events):
        scope = room_scope_events
        async with _client() as c:
            resp = await c.post(
                f"/workspace/events/{scope['event_a']}/rooms/99999/delete",
                cookies=scope["owner_cookie"],
                follow_redirects=False,
            )
        assert resp.status_code == 404

    @pytest.mark.anyio
    async def test_delete_room_rejects_admin_event_mismatch(self, admin_cookie, room_scope_events):
        from portal.database import get_room_by_id, get_session

        scope = room_scope_events
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{scope['event_a']}/rooms/{scope['room_b']}/delete",
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 404
        async with get_session() as s:
            assert await get_room_by_id(s, scope["room_b"]) is not None

    @pytest.mark.anyio
    async def test_room_coordinator_cannot_delete_room_on_legacy_path(self, room_scope_events):
        # Managing rooms is an Event owner permission (#757), on /admin/ paths too.
        from portal.database import get_room_by_id, get_session

        scope = room_scope_events
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{scope['event_a']}/rooms/{scope['room_a']}/delete",
                cookies=scope["coordinator_cookie"],
                follow_redirects=False,
            )
        assert resp.status_code == 403
        async with get_session() as s:
            assert await get_room_by_id(s, scope["room_a"]) is not None


# ---------------------------------------------------------------------------
# Booth CRUD
# ---------------------------------------------------------------------------


class TestBoothCRUD:
    @pytest.mark.anyio
    async def test_booth_list(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/",
                cookies=admin_cookie,
            )
        assert resp.status_code == 200
        assert b"English" in resp.content

    @pytest.mark.anyio
    async def test_create_booth(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/",
                data={"language_code": "fr", "language_name": "French"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/",
                cookies=admin_cookie,
            )
        assert b"French" in resp.content

    @pytest.mark.anyio
    async def test_create_duplicate_booth_shows_error(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/",
                data={"language_code": "en", "language_name": "English"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            assert resp.status_code == 303
            assert resp.headers["location"].endswith("/booths/?error=duplicate_language")
            page = await c.get(resp.headers["location"], cookies=admin_cookie)
        assert "Main Hall already has a booth for that language." in page.text

    @pytest.mark.anyio
    async def test_setup_wizard_duplicate_booth_shows_error(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/setup/booths",
                data={"room_id": str(room.id), "language_code": "en"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            assert resp.status_code == 303
            assert resp.headers["location"].endswith(f"/setup/rooms?room_id={room.id}&error=duplicate_language")
            page = await c.get(resp.headers["location"], cookies=admin_cookie)
        assert "That room already has a booth for that language." in page.text

    @pytest.mark.parametrize("wizard", [False, True])
    @pytest.mark.anyio
    async def test_duplicate_booth_inserted_concurrently_shows_error(
        self, admin_cookie, seed_event, monkeypatch, wizard
    ):
        from portal.routers import admin

        event, room, _ = seed_event
        real_check = admin._room_has_booth_language
        calls = []

        async def check_after_concurrent_insert(session, room_id, language_code):
            calls.append(room_id)
            if len(calls) == 1:
                return False
            return await real_check(session, room_id, language_code)

        monkeypatch.setattr(admin, "_room_has_booth_language", check_after_concurrent_insert)
        if wizard:
            url = f"/admin/events/{event.id}/setup/booths"
            data = {"room_id": str(room.id), "language_code": "en"}
        else:
            url = f"/admin/events/{event.id}/rooms/{room.id}/booths/"
            data = {"language_code": "en", "language_name": "English"}
        async with _client() as c:
            resp = await c.post(url, data=data, cookies=admin_cookie, follow_redirects=False)
        assert resp.status_code == 303
        assert "error=duplicate_language" in resp.headers["location"]
        assert len(calls) == 2

    @pytest.mark.anyio
    async def test_create_booth_in_missing_room_is_not_reported_as_duplicate(self, admin_cookie, seed_event):
        event, _, _ = seed_event
        async with _client() as c:
            booths_page = await c.post(
                f"/admin/events/{event.id}/rooms/9999/booths/",
                data={"language_code": "en", "language_name": "English"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            wizard = await c.post(
                f"/admin/events/{event.id}/setup/booths",
                data={"room_id": "9999", "language_code": "en"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        # A room that isn't part of the event is not found (#757), never reported as a duplicate.
        assert booths_page.status_code == 404
        assert wizard.status_code == 303
        assert "duplicate_language" not in wizard.headers["location"]

    @pytest.mark.anyio
    async def test_booth_detail(self, admin_cookie, seed_event):
        event, room, booth = seed_event
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/",
                cookies=admin_cookie,
            )
        assert resp.status_code == 200
        assert b"English" in resp.content
        assert b"whep" in resp.content.lower()

    @pytest.mark.anyio
    async def test_booth_detail_has_no_inline_script(self, admin_cookie, seed_event):
        """The pickers live in booth-detail.js; the page only ships their data (#1081)."""
        event, room, booth = seed_event
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/",
                cookies=admin_cookie,
            )
        assert resp.status_code == 200
        # Every script is external or a JSON data block, whatever attributes it carries.
        assert _inline_scripts(resp.text) == []
        assert "js/booth-detail.js" in resp.text
        data = _booth_detail_config(resp.text)
        assert {"code": "de", "name": "German"} in data["languages"]
        assert data["selected_codes"] == []

    @pytest.mark.anyio
    async def test_booth_detail_config_carries_saved_translation_languages(self, admin_cookie, seed_event):
        """Saved target languages reach the picker through the JSON config, and removed ones drop out (#1081)."""
        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        async with _client() as c:
            for languages in (["fr", "es"], ["fr"]):
                saved = await c.post(
                    f"{url}translation-settings",
                    data={
                        "translation_enabled": "true",
                        "translation_provider": "openai",
                        "translation_model": "gpt-4o-mini",
                        "translation_languages": languages,
                    },
                    cookies=admin_cookie,
                    follow_redirects=False,
                )
                assert saved.status_code == 303
                page = await c.get(url, cookies=admin_cookie)
                assert sorted(_booth_detail_config(page.text)["selected_codes"]) == sorted(languages)

    @pytest.mark.anyio
    async def test_inline_script_detector_flags_every_blocked_form(self):
        for blocked in (
            "<script>run()</script>",
            '<SCRIPT type="text/javascript">run()</SCRIPT>',
            '<script type="module">run()</script>',
            '<script data-src="x">run()</script>',
        ):
            assert _inline_scripts(blocked), blocked
        assert _inline_scripts('<script src="/static/js/a.js"></script>') == []
        assert _inline_scripts('<script type="application/json" id="x">{}</script>') == []

    @pytest.mark.anyio
    async def test_booth_detail_owner_gets_one_tab_per_job(self, admin_cookie, seed_event):
        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        async with _client() as c:
            html = (await c.get(url, cookies=admin_cookie)).text
        for tab in ("overview", "captions", "translations", "settings"):
            assert f'data-booth-tab="{tab}"' in html
            assert f'data-booth-panel="{tab}"' in html
        # Each tab saves on its own, so the three old stacked "Save Settings" buttons are gone.
        assert "Save Settings" not in html
        for action, label in (
            ("transcription-settings", "Save caption settings"),
            ("translation-settings", "Save translation settings"),
            ("edit", "Save booth details"),
        ):
            assert html.count(f'action="{url}{action}"') == 1
            assert label in html
        # The overlay link row from #1084 stays on the Overview tab.
        assert "Subtitles Overlay (OBS / vMix)" in html

    @pytest.mark.anyio
    async def test_booth_detail_coordinator_sees_the_overview_only(self, room_scope_events):
        scope = room_scope_events
        url = f"/admin/events/{scope['event_a']}/rooms/{scope['room_a']}/booths/{scope['booth_a']}/"
        async with _client() as c:
            resp = await c.get(url, cookies=scope["coordinator_cookie"])
        assert resp.status_code == 200
        assert "Participant Roster" in resp.text
        for owner_only in ("data-booth-tabs", "booth-detail.js", "Delete Booth", "transcription-settings"):
            assert owner_only not in resp.text

    @pytest.mark.anyio
    async def test_booth_detail_engines_come_from_the_room_catalog(self, admin_cookie, seed_event):
        from portal.crypto import encrypt_val
        from portal.models import Event

        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        async with _client() as c:
            html = (await c.get(url, cookies=admin_cookie)).text
        assert "Whisper (built in) — free, downloads the first time" in html
        assert "Built-in translator" in html
        assert "Deepgram Nova" not in html
        # Services without a key are named once, in a hint for each kind.
        assert html.count("appear here once you add their API key") == 2
        # Cloud captions also need the event's switch, so the captions hint says so.
        assert html.count("Enable External Transcription APIs") == 1

        await _update_row(Event, event.id, encrypted_deepgram_api_key=encrypt_val("k"), transcription_api_enabled=True)
        async with _client() as c:
            html = (await c.get(url, cookies=admin_cookie)).text
        assert "Deepgram Nova — uses your API key" in html

    @pytest.mark.anyio
    async def test_booth_detail_keeps_a_saved_model_that_is_no_longer_offered(self, admin_cookie, seed_event):
        from portal.models import DBBooth

        event, room, booth = seed_event
        await _update_row(
            DBBooth,
            booth.id,
            transcription_provider="elevenlabs",
            transcription_model="scribe_v2",
            translation_provider="anthropic",
            translation_model="claude-3-haiku-20240307",
        )
        async with _client() as c:
            html = (
                await c.get(f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/", cookies=admin_cookie)
            ).text
        # The old ElevenLabs name maps onto the current streaming model, selected once.
        assert 'value="scribe_v2_realtime" data-provider="elevenlabs" selected' in html
        assert 'value="scribe_v2"' not in html
        # A saved model that is not offered stays selectable, so saving never swaps it silently.
        assert (
            'value="claude-3-haiku-20240307" data-provider="anthropic" selected>claude-3-haiku-20240307 (current)'
            in html
        )
        # Its service has no key now: still selected, told how to keep it.
        assert '<option value="anthropic" selected>Anthropic — add its API key to keep using it</option>' in html

    @pytest.mark.anyio
    async def test_booth_detail_marks_a_shut_down_openai_realtime_model_as_retired(self, admin_cookie, seed_event):
        from portal.models import DBBooth

        event, room, booth = seed_event
        await _update_row(
            DBBooth, booth.id, transcription_provider="openai", transcription_model="gpt-4o-realtime-preview"
        )
        async with _client() as c:
            html = (
                await c.get(f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/", cookies=admin_cookie)
            ).text
        assert 'data-provider="openai" selected>gpt-4o-realtime-preview (retired)' in html
        assert 'value="gpt-live-transcribe" data-provider="openai"' in html
        assert 'value="gpt-4o-mini-realtime-preview"' not in html

    @pytest.mark.anyio
    async def test_retired_translation_models_are_not_offered_and_cannot_be_saved(self, admin_cookie, seed_event):
        from portal.models import DBBooth
        from portal.translations.constants import RETIRED_TRANSLATION_MODELS, TRANSLATION_MODELS

        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        assert not RETIRED_TRANSLATION_MODELS & set(TRANSLATION_MODELS["openai"])
        async with _client() as c:
            fresh = (await c.get(url, cookies=admin_cookie)).text
            await _update_row(DBBooth, booth.id, translation_provider="openai", translation_model="gpt-4-turbo")
            saved = (await c.get(url, cookies=admin_cookie)).text
            refused = await c.post(
                f"{url}translation-settings",
                data={"translation_enabled": "on", "translation_provider": "openai", "translation_model": "gpt-4-turbo"},
                headers={"accept": "text/html"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert 'value="gpt-4-turbo"' not in fresh and "has been retired" not in fresh
        assert 'data-provider="openai" selected>gpt-4-turbo (retired)' in saved
        assert "The saved translation model <code>gpt-4-turbo</code> has been retired" in saved
        assert refused.status_code == 400
        assert "gpt-4-turbo has been retired and no longer translates" in refused.text

    @pytest.mark.anyio
    async def test_saving_a_tab_returns_to_it_with_a_notice(self, admin_cookie, seed_event):
        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        async with _client() as c:
            translation = await c.post(
                f"{url}translation-settings",
                data={"translation_provider": "local", "translation_model": "nllb-200-distilled-600M"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            details = await c.post(
                f"{url}edit",
                data={"language_name": "English", "language_code": "en"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            pages = {
                saved: (await c.get(f"{url}?saved={saved}", cookies=admin_cookie)).text
                for saved in ("translations", "settings")
            }
        assert translation.headers["location"] == f"{url}?saved=translations#translations"
        assert details.headers["location"] == f"{url}?saved=settings#settings"
        assert "Translation settings saved." in pages["translations"]
        assert "Booth details saved." in pages["settings"]

    @pytest.mark.anyio
    async def test_booth_detail_ignores_unknown_notice_keys(self, admin_cookie, seed_event):
        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        async with _client() as c:
            html = (await c.get(f"{url}?saved=<b>hi</b>&worker=restarted", cookies=admin_cookie)).text
        assert "alert-success" not in html
        assert "<b>hi</b>" not in html

    @pytest.mark.anyio
    async def test_saving_captions_says_what_happened_to_the_worker(self, admin_cookie, seed_event, monkeypatch):
        from types import SimpleNamespace

        from portal.routers import admin
        from portal.transcription.worker import State, WorkerCapacityError

        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        calls: list[str] = []

        async def stop(*_args, **_kwargs):
            calls.append("stop")

        async def start(*_args, **_kwargs):
            calls.append("start")

        async def broadcast(*_args, **_kwargs):
            pass

        monkeypatch.setattr(admin, "stop_transcription_worker", stop)
        monkeypatch.setattr(admin, "start_transcription_worker", start)
        monkeypatch.setattr(admin, "broadcast_transcription", broadcast)

        async def save(c, enabled: bool):
            data = {"transcription_provider": "local", "transcription_model": "tiny"}
            if enabled:
                data["transcription_enabled"] = "true"
            resp = await c.post(f"{url}transcription-settings", data=data, cookies=admin_cookie, follow_redirects=False)
            assert resp.status_code == 303
            location = resp.headers["location"]
            page = await c.get(location.split("#")[0], cookies=admin_cookie)
            return location, page.text

        async with _client() as c:
            # Nobody is live: nothing to restart, the settings wait for the next session.
            location, page = await save(c, enabled=True)
            assert location == f"{url}?saved=captions#captions"
            assert "Caption settings saved. These settings are used the next time an interpreter goes live." in page
            assert calls == []

            # An interpreter is in the booth but not broadcasting: no stream to read, so no worker is started.
            monkeypatch.setattr(
                admin.booths,
                "get_booth_sync",
                lambda _bid: SimpleNamespace(active_interpreter_id="p1", ingest_status="disconnected", participants={}),
            )
            monkeypatch.setattr(admin, "active_workers", {})
            location, page = await save(c, enabled=True)
            assert location == f"{url}?saved=captions#captions"
            assert "Caption settings saved. These settings are used the next time an interpreter goes live." in page
            assert "The caption worker was restarted" not in page
            assert calls == []

            monkeypatch.setattr(
                admin.booths,
                "get_booth_sync",
                lambda _bid: SimpleNamespace(active_interpreter_id="p1", ingest_status="connected", participants={}),
            )
            bid = admin.make_booth_id(event.slug, booth.room_id, booth.language_code)
            monkeypatch.setattr(admin, "active_workers", {bid: SimpleNamespace(state=State.RUNNING)})  # a worker is running
            location, page = await save(c, enabled=True)
            assert location == f"{url}?saved=captions&worker=kept#captions"
            assert "The caption worker was restarted" not in page
            assert "Nothing changed, so the caption worker kept running." in page
            assert calls == []

            await _update_row(type(booth), booth.id, transcription_model="base")
            location, page = await save(c, enabled=True)
            assert location == f"{url}?saved=captions&worker=restarted#captions"
            assert "Caption settings saved. The caption worker was restarted with the saved settings." in page
            assert calls == ["stop", "start"]

            location, page = await save(c, enabled=False)
            assert location == f"{url}?saved=captions&worker=stopped#captions"
            assert "The caption worker was stopped." in page
            assert calls == ["stop", "start", "stop"]

            # Captions were already off and stay off: say so instead of "next time an interpreter goes live".
            location, page = await save(c, enabled=False)
            assert location == f"{url}?saved=captions&worker=off#captions"
            assert "Caption settings saved. Captions stay off." in page
            assert "next time an interpreter" not in page
            assert calls == ["stop", "start", "stop", "stop"]

            # The worker cannot start (system at capacity): the save is kept and the page says so.
            async def full(*_args, **_kwargs):
                raise WorkerCapacityError("System at maximum capacity (10 concurrent transcription booths).")

            monkeypatch.setattr(admin, "start_transcription_worker", full)
            monkeypatch.setattr(admin, "active_workers", {})
            location, page = await save(c, enabled=True)
            assert location == f"{url}?saved=captions&worker=failed#captions"
            assert "The caption worker could not be started" in page
            assert calls == ["stop", "start", "stop", "stop", "stop"]

            # The settings were saved but nothing is running, so saving again with no changes retries the start.
            monkeypatch.setattr(admin, "start_transcription_worker", start)
            location, page = await save(c, enabled=True)
            assert location == f"{url}?saved=captions&worker=restarted#captions"
            assert "The caption worker was restarted with the saved settings." in page
            assert calls == ["stop", "start", "stop", "stop", "stop", "stop", "start"]

            # A dead worker left in the registry is not "kept running": saving again with no changes restarts it.
            monkeypatch.setattr(admin, "active_workers", {bid: SimpleNamespace(state=State.STOPPED)})
            location, page = await save(c, enabled=True)
            assert location == f"{url}?saved=captions&worker=restarted#captions"
            assert calls[-2:] == ["stop", "start"]

            # A worker that is shutting down is not "kept running" either: it is replaced.
            monkeypatch.setattr(admin, "active_workers", {bid: SimpleNamespace(state=State.STOPPING)})
            location, page = await save(c, enabled=True)
            assert location == f"{url}?saved=captions&worker=restarted#captions"
            assert calls[-2:] == ["stop", "start"]

            # ffmpeg could not be launched after the start call returned: the page must not say "restarted".
            async def start_then_fail(*_args, **_kwargs):
                calls.append("start")

            async def not_started(_bid):
                return False

            monkeypatch.setattr(admin, "start_transcription_worker", start_then_fail)
            monkeypatch.setattr(admin, "wait_for_worker_start", not_started)
            location, page = await save(c, enabled=True)
            assert location == f"{url}?saved=captions&worker=failed#captions"
            assert "The caption worker could not be started" in page

    @pytest.mark.anyio
    async def test_captions_can_be_turned_off_when_the_saved_service_lost_its_key(self, admin_cookie, seed_event):
        """Only turning captions on needs a working key; turning them off must never be blocked (#1081)."""
        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        from portal.models import Event

        await _update_row(Event, event.id, transcription_api_enabled=True)
        await _update_row(type(booth), booth.id, transcription_enabled=True, transcription_provider="deepgram", transcription_model="nova-2")
        data = {"transcription_provider": "deepgram", "transcription_model": "nova-2"}
        async with _client() as c:
            # On with no key for the service: refused.
            refused = await c.post(
                f"{url}transcription-settings",
                data={**data, "transcription_enabled": "true"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            # Off with the same service: saved, still the same service and model.
            off = await c.post(f"{url}transcription-settings", data=data, cookies=admin_cookie, follow_redirects=False)
            # A service or model name that does not exist is still rejected.
            bogus = await c.post(
                f"{url}transcription-settings",
                data={"transcription_provider": "deepgram", "transcription_model": "nope"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        # No key: back on the Captions tab with a notice, nothing changed.
        assert refused.status_code == 303
        assert refused.headers["location"] == f"{url}?error=no_key#captions"
        assert off.status_code == 303
        assert bogus.status_code == 400
        from portal.database import get_session

        async with get_session() as sess:
            saved = await sess.get(type(booth), booth.id)
        assert saved.transcription_enabled is False
        assert saved.transcription_provider == "deepgram"
        assert saved.transcription_model == "nova-2"

    @pytest.mark.anyio
    async def test_captions_on_with_the_event_switch_off_returns_a_notice(self, admin_cookie, seed_event):
        from portal.crypto import encrypt_val
        from portal.models import Event

        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        await _update_row(Event, event.id, encrypted_openai_api_key=encrypt_val("k"), transcription_api_enabled=False)
        async with _client() as c:
            on = await c.post(
                f"{url}transcription-settings",
                data={"transcription_enabled": "true", "transcription_provider": "openai", "transcription_model": "whisper-1"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            page = (await c.get(on.headers["location"].split("#")[0], cookies=admin_cookie)).text
        assert on.status_code == 303
        assert on.headers["location"] == f"{url}?error=api_off#captions"
        assert "External transcription is turned off for this event" in page

    @pytest.mark.anyio
    async def test_captions_on_with_the_switch_off_and_no_key_names_both_problems(self, admin_cookie, seed_event):
        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        async with _client() as c:
            on = await c.post(
                f"{url}transcription-settings",
                data={"transcription_enabled": "true", "transcription_provider": "openai", "transcription_model": "whisper-1"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            page = (await c.get(on.headers["location"].split("#")[0], cookies=admin_cookie)).text
        assert on.headers["location"] == f"{url}?error=api_off_no_key#captions"
        assert "turned off for this event and that service has no API key" in page

    @pytest.mark.anyio
    async def test_saved_model_is_only_selected_under_the_saved_service(self, admin_cookie, seed_event, monkeypatch):
        from portal.models import DBBooth
        from portal.routers import admin

        # The same model name offered by two services: only the saved service's option may be selected.
        monkeypatch.setattr(admin, "TRANSLATION_MODELS", {"openai": ["shared-model"], "groq": ["shared-model"]})
        event, room, booth = seed_event
        await _update_row(DBBooth, booth.id, translation_provider="groq", translation_model="shared-model")
        async with _client() as c:
            html = (
                await c.get(f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/", cookies=admin_cookie)
            ).text
        assert 'data-provider="groq" selected>' in html
        assert 'data-provider="openai" selected>' not in html

    @pytest.mark.anyio
    async def test_kept_service_uses_the_proper_brand_name(self, admin_cookie, seed_event):
        from portal.models import DBBooth

        event, room, booth = seed_event
        await _update_row(
            DBBooth,
            booth.id,
            transcription_provider="openai",
            translation_provider="openrouter",
            translation_model="meta-llama/llama-3.3-70b-instruct",
        )
        async with _client() as c:
            html = (
                await c.get(f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/", cookies=admin_cookie)
            ).text
        assert '<option value="openai" selected>OpenAI — add its API key to keep using it</option>' in html
        assert '<option value="openrouter" selected>OpenRouter — add its API key to keep using it</option>' in html
        assert "Openai" not in html

    @pytest.mark.anyio
    async def test_kept_service_the_server_cannot_run_names_the_server_reason(
        self, admin_cookie, seed_event, monkeypatch
    ):
        from portal import room_setup
        from portal.models import DBBooth

        monkeypatch.setattr(room_setup, "find_spec", lambda name: None if name == "riva" else object())
        event, room, booth = seed_event
        await _update_row(DBBooth, booth.id, transcription_provider="nvidia", transcription_model="parakeet-rnnt")
        async with _client() as c:
            html = (
                await c.get(f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/", cookies=admin_cookie)
            ).text
        assert '<option value="nvidia" selected>NVIDIA — not available on this server</option>' in html
        assert "NVIDIA needs the server" in html
        assert "NVIDIA — add its API key to keep using it" not in html

    @pytest.mark.anyio
    async def test_a_worker_that_fails_to_start_shows_the_notice_not_a_500(self, admin_cookie, seed_event, monkeypatch):
        from types import SimpleNamespace

        from portal.routers import admin

        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"

        async def noop(*_args, **_kwargs):
            pass

        from portal.transcription.worker import WorkerCapacityError

        failure: list[Exception] = []

        async def broken(*_args, **_kwargs):
            raise failure[0]

        monkeypatch.setattr(admin, "stop_transcription_worker", noop)
        monkeypatch.setattr(admin, "broadcast_transcription", noop)
        monkeypatch.setattr(admin, "start_transcription_worker", broken)
        monkeypatch.setattr(
            admin.booths,
            "get_booth_sync",
            lambda _bid: SimpleNamespace(active_interpreter_id="p1", ingest_status="connected", participants={}),
        )
        from portal.database import get_session

        submitted = {"transcription_enabled": "true", "transcription_provider": "local", "transcription_model": "base"}
        # Whatever makes the start fail (a full system, a missing library, anything else), the old worker is already
        # stopped and the settings are saved, so the page shows the notice instead of a 500.
        for error in (WorkerCapacityError("full"), ImportError("faster_whisper is missing"), RuntimeError("boom")):
            failure[:] = [error]
            await _update_row(
                type(booth),
                booth.id,
                transcription_enabled=False,
                transcription_provider="local",
                transcription_model="tiny",
            )
            async with _client() as c:
                resp = await c.post(
                    f"{url}transcription-settings", data=submitted, cookies=admin_cookie, follow_redirects=False
                )
                assert resp.status_code == 303, type(error).__name__
                assert resp.headers["location"] == f"{url}?saved=captions&worker=failed#captions"
                page = (await c.get(f"{url}?saved=captions&worker=failed", cookies=admin_cookie)).text
            assert "The caption worker could not be started" in page
            # The notice says the settings were saved, so they must be.
            async with get_session() as sess:
                saved = await sess.get(type(booth), booth.id)
            assert (saved.transcription_enabled, saved.transcription_provider, saved.transcription_model) == (
                True,
                "local",
                "base",
            ), type(error).__name__

    @pytest.mark.anyio
    async def test_an_unsupported_saved_model_does_not_block_captions(self, admin_cookie, seed_event):
        from portal.database import get_session

        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        # Captions start on, so the first save is a real on -> off change.
        await _update_row(
            type(booth),
            booth.id,
            transcription_enabled=True,
            transcription_provider="local",
            transcription_model="retired-model",
        )
        data = {"transcription_provider": "local", "transcription_model": "retired-model"}
        async with _client() as c:
            off = await c.post(f"{url}transcription-settings", data=data, cookies=admin_cookie, follow_redirects=False)
            on = await c.post(
                f"{url}transcription-settings",
                data={**data, "transcription_enabled": "true"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            page = (await c.get(on.headers["location"].split("#")[0], cookies=admin_cookie)).text
        assert off.status_code == 303
        assert off.headers["location"] == f"{url}?saved=captions#captions"
        assert on.status_code == 303
        assert on.headers["location"] == f"{url}?error=model#captions"
        assert "That caption model is no longer supported" in page
        async with get_session() as sess:
            saved = await sess.get(type(booth), booth.id)
        assert saved.transcription_enabled is False
        assert saved.transcription_model == "retired-model"

    @pytest.mark.anyio
    async def test_captions_cannot_be_turned_on_with_a_service_the_server_cannot_run(
        self, admin_cookie, seed_event, monkeypatch
    ):
        from portal import room_setup
        from portal.database import get_session

        monkeypatch.setattr(room_setup, "find_spec", lambda name: None if name == "riva" else object())
        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        await _update_row(
            type(booth), booth.id, transcription_enabled=True, transcription_provider="nvidia", transcription_model="parakeet-rnnt"
        )
        data = {"transcription_provider": "nvidia", "transcription_model": "parakeet-rnnt"}
        async with _client() as c:
            on = await c.post(
                f"{url}transcription-settings",
                data={**data, "transcription_enabled": "true"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            page = (await c.get(on.headers["location"].split("#")[0], cookies=admin_cookie)).text
            # Turning captions off is never blocked.
            off = await c.post(f"{url}transcription-settings", data=data, cookies=admin_cookie, follow_redirects=False)
        assert on.status_code == 303
        assert on.headers["location"] == f"{url}?error=server#captions"
        assert "That service is not available on this server" in page
        assert off.status_code == 303
        assert off.headers["location"] == f"{url}?saved=captions#captions"
        async with get_session() as sess:
            saved = await sess.get(type(booth), booth.id)
        assert saved.transcription_enabled is False

    @pytest.mark.anyio
    async def test_kept_service_with_a_key_but_the_event_switch_off_says_to_turn_it_on(self, admin_cookie, seed_event):
        from portal.crypto import encrypt_val
        from portal.models import DBBooth, Event

        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        await _update_row(DBBooth, booth.id, transcription_provider="openai", transcription_model="whisper-1")
        await _update_row(Event, event.id, encrypted_openai_api_key=encrypt_val("k"), transcription_api_enabled=False)
        async with _client() as c:
            html = (await c.get(url, cookies=admin_cookie)).text
        assert "OpenAI — turn on external transcription to keep using it" in html
        assert "OpenAI — add its API key" not in html

        # With the switch on and the key present the service is offered normally, so no "kept" option remains.
        await _update_row(Event, event.id, transcription_api_enabled=True)
        async with _client() as c:
            html = (await c.get(url, cookies=admin_cookie)).text
        assert "keep using it" not in html.split('id="transcription_provider"')[1].split("</select>")[0]

    @pytest.mark.anyio
    async def test_coordinator_view_skips_the_engine_catalog(self, room_scope_events, monkeypatch):
        from portal.routers import admin

        def boom(*_args, **_kwargs):
            raise AssertionError("coordinators never see the engine catalog")

        monkeypatch.setattr(admin, "engine_catalog", boom)
        monkeypatch.setattr(admin, "booth_speech_models", boom)
        scope = room_scope_events
        url = f"/admin/events/{scope['event_a']}/rooms/{scope['room_a']}/booths/{scope['booth_a']}/"
        async with _client() as c:
            resp = await c.get(url, cookies=scope["coordinator_cookie"])
        assert resp.status_code == 200
        assert "Participant Roster" in resp.text

    @pytest.mark.anyio
    async def test_booth_detail_shows_next_steps_until_the_booth_is_configured(self, admin_cookie, seed_event):
        from portal.database import create_invite_token, get_session

        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        async with _client() as c:
            fresh = (await c.get(url, cookies=admin_cookie)).text
            # Inviting an interpreter does not configure captions or translations, so the list stays.
            async with get_session() as s:
                await create_invite_token(s, booth_id=booth.id, role="interpreter")
            invited = (await c.get(url, cookies=admin_cookie)).text
            await c.post(
                f"{url}transcription-settings",
                data={
                    "transcription_enabled": "true",
                    "transcription_provider": "local",
                    "transcription_model": "tiny",
                },
                cookies=admin_cookie,
            )
            configured = (await c.get(url, cookies=admin_cookie)).text
        assert "Here's what's next" in fresh
        assert 'data-booth-tab-link="captions"' in fresh
        assert 'data-booth-tab-link="translations"' in fresh
        assert "Here's what's next" in invited
        assert "Here's what's next" not in configured

    @pytest.mark.anyio
    async def test_a_new_booth_offers_a_real_translation_service(self, admin_cookie, seed_event):
        """A new booth has no translation service saved; the form must not post the text "None" (#1081)."""
        event, room, booth = seed_event
        url = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        async with _client() as c:
            html = (await c.get(url, cookies=admin_cookie)).text
            # Saving the tab with the first service it offers must work.
            saved = await c.post(
                f"{url}translation-settings",
                data={"translation_provider": "local", "translation_model": "nllb-200-distilled-600M"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert 'value="None"' not in html
        assert "None — add its API key" not in html
        assert 'data-provider="None"' not in html
        assert saved.status_code == 303

    @pytest.mark.anyio
    async def test_booth_detail_shows_whep_url(self, admin_cookie, seed_event):
        event, room, booth = seed_event
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/",
                cookies=admin_cookie,
            )
        assert b"testcon/1/en/whep" in resp.content

    @pytest.mark.anyio
    async def test_booth_and_room_pages_link_the_subtitle_overlay(self, admin_cookie, seed_event):
        event, room, booth = seed_event
        booth_page = f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/"
        room_page = f"/admin/events/{event.id}/rooms/{room.id}/"
        overlay = f"/overlay/{event.slug}/{room.id}/{booth.language_code}?code=ROOM42".encode()

        async with _client() as c:
            no_code = await c.get(booth_page, cookies=admin_cookie)
        assert b"Subtitles Overlay (OBS / vMix)" in no_code.content
        assert b"Generate a listener join code" in no_code.content
        assert b"/overlay/" not in no_code.content

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            assert db_event is not None
            db_event.listener_join_code = "ROOM42"

        async with _client() as c:
            booth_resp = await c.get(booth_page, cookies=admin_cookie)
            room_resp = await c.get(room_page, cookies=admin_cookie)
        assert overlay in booth_resp.content
        assert b'data-copy-target="overlay-url"' in booth_resp.content
        assert overlay in room_resp.content
        assert b"Captions overlay" in room_resp.content

    @pytest.mark.anyio
    async def test_booth_detail_shows_mediamtx_path(self, admin_cookie, seed_event):
        event, room, booth = seed_event
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/",
                cookies=admin_cookie,
            )
        assert b"testcon/1/en" in resp.content

    @pytest.mark.anyio
    async def test_team_page_shows_booth_invite_links(self, admin_cookie, seed_event):
        # Invite links moved from the booth page to the event's Team page (#757).
        event, room, booth = seed_event
        from portal.database import create_invite_token, get_session

        async with get_session() as s:
            await create_invite_token(s, booth_id=booth.id, role="interpreter", label="Alice")

        async with _client() as c:
            booth_page = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/",
                cookies=admin_cookie,
            )
            team_page = await c.get(f"/admin/events/{event.id}/team/", cookies=admin_cookie)
        assert b"Alice" not in booth_page.content
        assert b"/team/" in booth_page.content
        assert b"Alice" in team_page.content
        assert b"Interpreter" in team_page.content

    @pytest.mark.anyio
    async def test_delete_booth(self, admin_cookie, seed_event):
        event, room, booth = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/delete",
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303

    @pytest.mark.anyio
    async def test_delete_relay_booth_clears_the_rooms_pointer(self, admin_cookie, seed_event):
        """The room page shows Relay Booth as None after the delete; the row must agree."""
        from portal.database import get_room_by_id, get_session

        event, room, booth = seed_event
        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/edit",
                data={"form_section": "relay", "relay_booth_id": str(booth.id)},
                cookies=admin_cookie,
                follow_redirects=False,
            )
            assert resp.status_code == 303
        async with get_session() as s:
            assert (await get_room_by_id(s, room.id)).relay_booth_id == booth.id

        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/delete",
                cookies=admin_cookie,
                follow_redirects=False,
            )
        assert resp.status_code == 303
        async with get_session() as s:
            assert (await get_room_by_id(s, room.id)).relay_booth_id is None

    @pytest.mark.anyio
    async def test_deleted_relay_booth_is_not_resurrected_by_a_reused_id(self, admin_cookie, seed_event):
        """A new booth reusing the deleted booth's rowid must not inherit the relay slot.

        Without the fix the interpreter is handed the new booth's WHEP URL, which can
        be another room in another language, while the room page still shows None.
        """
        from portal.auth import create_participant_token
        from portal.database import (
            create_booth,
            create_room,
            get_room_by_id,
            get_session,
            list_booths_for_room,
        )

        # seed_event's booth is where the interpreter sits, so the relay booth is created
        # after it and holds the highest booth id. Deleting the highest id is what frees it
        # for reuse; deleting a lower one leaves max() untouched and proves nothing.
        event, room, own = seed_event
        async with get_session() as s:
            relay_booth = await create_booth(
                s, event_id=event.id, room_id=room.id, language_code="es", language_name="Spanish"
            )
            other_room = await create_room(s, event_id=event.id, display_name="Hall B")
            own_id, other_room_id, relay_id = own.id, other_room.id, relay_booth.id
        assert relay_id > own_id

        async with _client() as c:
            await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/edit",
                data={"form_section": "relay", "relay_booth_id": str(relay_id)},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        session_cookie = {
            "session_token": create_participant_token(
                booth_id=own_id,
                role="interpreter",
                event_slug=event.slug,
                room_id=room.id,
                language_code="en",
            )
        }
        async with _client() as c:
            page = await c.get(f"/interpreter/{event.slug}/{room.id}/en", cookies=session_cookie)
        assert resolve_relay_attr(page.text) != "", "relay was never configured, so nothing is proven"
        # Interpreters listening to the relay booth are not listeners (#1166).
        assert resolve_relay_attr(page.text).endswith("/whep?monitor=1")

        async with _client() as c:
            resp = await c.post(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/{relay_id}/delete",
                cookies=admin_cookie,
                follow_redirects=False,
            )
            assert resp.status_code == 303
            # a booth added to the other room can take the freed rowid
            await c.post(
                f"/admin/events/{event.id}/rooms/{other_room_id}/booths/",
                data={"language_code": "fr", "language_name": "French"},
                cookies=admin_cookie,
                follow_redirects=False,
            )
        async with get_session() as s:
            new_booth = (await list_booths_for_room(s, other_room_id))[0]
            assert (await get_room_by_id(s, room.id)).relay_booth_id is None
        # without this the replacement never occupies the freed id and the stale-pointer
        # path is not exercised at all
        assert new_booth.id == relay_id, f"no rowid reuse: {new_booth.id} != {relay_id}"

        async with _client() as c:
            page = await c.get(f"/interpreter/{event.slug}/{room.id}/en", cookies=session_cookie)
        after = resolve_relay_attr(page.text)
        assert f"/{other_room_id}/{new_booth.language_code}/" not in after, after
        assert not after.startswith("http"), f"still handed a relay stream: {after}"

    @pytest.mark.anyio
    async def test_booth_not_found(self, admin_cookie, seed_event):
        event, room, _ = seed_event
        async with _client() as c:
            resp = await c.get(
                f"/admin/events/{event.id}/rooms/{room.id}/booths/99999/",
                cookies=admin_cookie,
            )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Auth unit tests
# ---------------------------------------------------------------------------


class TestAdminToken:
    @pytest.mark.anyio
    async def test_create_user_token_has_admin_claim(self, setup_db):
        token = create_user_token(user_id=1, email="admin@example.com", is_admin=True)
        payload = decode_token(token)
        assert payload["is_admin"] is True
        assert payload["user"] is True
        assert "exp" in payload
        assert "iat" in payload

    @pytest.mark.anyio
    async def test_admin_user_token_is_valid_jwt(self, setup_db):
        token = create_user_token(user_id=1, email="admin@example.com", is_admin=True)
        payload = decode_token(token)
        assert isinstance(payload, dict)


# ---------------------------------------------------------------------------
# API Key Tests
# ---------------------------------------------------------------------------


class TestAPIKeyBOLA:
    @pytest.mark.anyio
    async def test_api_key_bola_protection(self, setup_db):
        from portal.auth import create_user_token
        from portal.database import create_api_key, create_event, create_user, get_session, set_event_membership

        async with get_session() as session:
            # Create two events
            event1 = await create_event(session, slug="event1", display_name="Event 1")
            event2 = await create_event(session, slug="event2", display_name="Event 2")

            # Create a user who is only admin of Event 1
            user1 = await create_user(session, email="user1@example.com", display_name="User 1")
            await set_event_membership(session, user_id=user1.id, event_id=event1.id, role="event_owner")

            # Create an API key in Event 2
            api_key2, _ = await create_api_key(session, event2.id, name="Event 2 Key")
            key_id = api_key2.id

        token = create_user_token(user_id=user1.id, email=user1.email)

        async with _client() as c:
            c.cookies.set("user_token", token)

            # Try to access Event 2's API Keys
            res_list = await c.get(f"/admin/api/events/{event2.id}/api-keys")
            assert res_list.status_code == 403

            res_post = await c.post(f"/admin/api/events/{event2.id}/api-keys", json={"name": "hacked"})
            assert res_post.status_code == 403

            res_delete = await c.delete(f"/admin/api/events/{event2.id}/api-keys/{key_id}")
            assert res_delete.status_code == 403

    @pytest.mark.anyio
    async def test_api_key_room_coordinator_blocked(self, setup_db):
        from portal.auth import create_user_token
        from portal.database import (
            create_api_key,
            create_event,
            create_room,
            create_user,
            get_session,
            set_room_membership,
        )

        async with get_session() as session:
            # Create an event and a room
            event = await create_event(session, slug="event-coordinator", display_name="Event Coordinator")
            room = await create_room(session, event_id=event.id, display_name="Room 1")

            # Create a user who is only a room coordinator for Room 1
            user = await create_user(session, email="coordinator@example.com", display_name="Coordinator")
            await set_room_membership(session, user_id=user.id, room_id=room.id, role="room_coordinator")

            # Create an API key in the event to test deletion
            api_key, _ = await create_api_key(session, event.id, name="Event Key")
            key_id = api_key.id
            event_id = event.id

        token = create_user_token(user_id=user.id, email=user.email)

        async with _client() as c:
            c.cookies.set("user_token", token)

            # Try to list keys
            res_list = await c.get(f"/admin/api/events/{event_id}/api-keys")
            assert res_list.status_code == 403

            # Try to create key
            res_post = await c.post(f"/admin/api/events/{event_id}/api-keys", json={"name": "hacked"})
            assert res_post.status_code == 403

            # Try to delete key
            res_delete = await c.delete(f"/admin/api/events/{event_id}/api-keys/{key_id}")
            assert res_delete.status_code == 403


@pytest.mark.anyio
async def test_workspace_api_key_creation_requires_csrf(setup_db):
    from portal.auth import create_user_token
    from portal.database import create_event, create_user, get_session, set_event_membership

    async with get_session() as session:
        event = await create_event(session, slug="csrf-api", display_name="CSRF API")
        user = await create_user(session, email="csrf-api@example.com", display_name="CSRF API User")
        await set_event_membership(session, user_id=user.id, event_id=event.id, role="event_owner")
        event_id = event.id
        user_id = user.id
        user_email = user.email

    user_token = create_user_token(user_id=user_id, email=user_email)
    url = f"/workspace/api/events/{event_id}/api-keys"

    async with _raw_client() as client:
        # Missing CSRF cookie and header.
        response = await client.post(
            url,
            cookies={"user_token": user_token},
            json={"name": "Missing Token"},
        )
        assert response.status_code == 403

        # Mismatched cookie and header.
        response = await client.post(
            url,
            cookies={"user_token": user_token, "admin_csrf": "cookie-token"},
            headers={"X-CSRF-Token": "wrong-token"},
            json={"name": "Wrong Token"},
        )
        assert response.status_code == 403

        # Matching, session-bound CSRF cookie and header.
        from portal.auth import generate_admin_csrf_token

        session_id = decode_token(user_token)["jti"]
        csrf_token = generate_admin_csrf_token(session_id)

        response = await client.post(
            url,
            cookies={"user_token": user_token, "admin_csrf": csrf_token},
            headers={"X-CSRF-Token": csrf_token},
            json={"name": "Valid Token"},
        )
        assert response.status_code == 200
        assert response.json()["name"] == "Valid Token"


class TestAPIKeyCRUD:
    @pytest.mark.anyio
    async def test_api_key_lifecycle(self, setup_db):
        from portal.auth import create_user_token
        from portal.database import create_event, create_user, get_session, set_event_membership

        async with get_session() as session:
            event = await create_event(session, slug="event-api", display_name="Event API")
            user = await create_user(session, email="apiadmin@example.com", display_name="API Admin")
            await set_event_membership(session, user_id=user.id, event_id=event.id, role="event_owner")
            event_id = event.id
            user_id = user.id
            user_email = user.email

        token = create_user_token(user_id=user_id, email=user_email)

        async with _client() as c:
            c.cookies.set("user_token", token)

            # Initially empty
            res = await c.get(f"/workspace/api/events/{event_id}/api-keys")
            assert res.status_code == 200
            assert res.json() == []

            # Create API key
            res = await c.post(f"/workspace/api/events/{event_id}/api-keys", json={"name": "Integration Key"})
            assert res.status_code == 200
            data = res.json()
            assert data["name"] == "Integration Key"
            assert "raw_key" in data
            assert data["raw_key"].startswith("vb_")

            key_id = data["id"]

            # Prevent duplicate name
            res_dup = await c.post(f"/workspace/api/events/{event_id}/api-keys", json={"name": "Integration Key"})
            assert res_dup.status_code == 400
            assert "already exists" in res_dup.json()["detail"]

            # Prevent blank name
            res_blank = await c.post(f"/workspace/api/events/{event_id}/api-keys", json={"name": "   "})
            assert res_blank.status_code == 400
            assert "cannot be blank" in res_blank.json()["detail"]

            # List keys (should contain 1)
            res = await c.get(f"/workspace/api/events/{event_id}/api-keys")
            assert res.status_code == 200
            keys = res.json()
            assert len(keys) == 1
            assert keys[0]["id"] == key_id
            assert keys[0]["name"] == "Integration Key"
            assert keys[0]["created_at"].endswith("+00:00")
            assert "raw_key" not in keys[0]

            # Revoke key
            res_del = await c.delete(f"/workspace/api/events/{event_id}/api-keys/{key_id}")
            assert res_del.status_code == 200
            assert res_del.json() == {"success": True}

            # Repeated revoke of the same key returns 404
            res_del_again = await c.delete(f"/workspace/api/events/{event_id}/api-keys/{key_id}")
            assert res_del_again.status_code == 404
            assert res_del_again.json()["detail"] == "API Key not found or already revoked"

            # List keys (should be empty again)
            res = await c.get(f"/workspace/api/events/{event_id}/api-keys")
            assert res.status_code == 200
            assert res.json() == []

            # Duplicate name is now allowed since the old one is revoked
            res_remake = await c.post(f"/workspace/api/events/{event_id}/api-keys", json={"name": "Integration Key"})
            assert res_remake.status_code == 200
            assert res_remake.json()["name"] == "Integration Key"

    @pytest.mark.anyio
    async def test_concurrent_api_key_revocation(self, concurrent_db, monkeypatch):
        """Competing revocations reach the update together and only one succeeds."""
        from portal.auth import create_user_token
        from portal.database import create_event, create_user, get_session, set_event_membership

        async with get_session() as session:
            event = await create_event(session, slug="event-concur-api", display_name="Event Concur API")
            user = await create_user(session, email="concuradmin@example.com", display_name="Concur Admin")
            await set_event_membership(session, user_id=user.id, event_id=event.id, role="event_owner")
            event_id = event.id
            user_id = user.id
            user_email = user.email

        token = create_user_token(user_id=user_id, email=user_email)

        async with _client() as c:
            c.cookies.set("user_token", token)

            # Create an active key
            res = await c.post(f"/workspace/api/events/{event_id}/api-keys", json={"name": "Race Key"})
            assert res.status_code == 200
            key_id = res.json()["id"]

            barrier = asyncio.Barrier(2)
            updates_reached = 0
            execute = AsyncSession.execute

            async def competing_execute(session, statement, *args, **kwargs):
                """Hold both revocation writes until both requests reach the database."""
                nonlocal updates_reached
                if isinstance(statement, Update) and statement.table.name == EventAPIKey.__tablename__:
                    updates_reached += 1
                    await asyncio.wait_for(barrier.wait(), timeout=5)
                return await execute(session, statement, *args, **kwargs)

            monkeypatch.setattr(AsyncSession, "execute", competing_execute)

            req1 = c.delete(f"/workspace/api/events/{event_id}/api-keys/{key_id}")
            req2 = c.delete(f"/workspace/api/events/{event_id}/api-keys/{key_id}")
            res1, res2 = await asyncio.gather(req1, req2)

            assert updates_reached == 2
            status_codes = sorted([res1.status_code, res2.status_code])
            assert status_codes == [200, 404]

            success_res = res1 if res1.status_code == 200 else res2
            error_res = res1 if res1.status_code == 404 else res2
            assert success_res.json() == {"success": True}
            assert error_res.json()["detail"] == "API Key not found or already revoked"

    @pytest.mark.anyio
    async def test_hmac_sha256_hashing(self, setup_db):
        import hashlib
        import hmac

        from portal.config import settings
        from portal.database import create_api_key, create_event, get_session, verify_api_key

        async with get_session() as session:
            event = await create_event(session, slug="hmac-event", display_name="HMAC Event")
            api_key, raw_key = await create_api_key(session, event.id, "HMAC Test Key")

            # Verify the key using the helper function
            verified_key = await verify_api_key(session, raw_key)
            assert verified_key is not None
            assert verified_key.id == api_key.id

            # Manually verify that it uses HMAC-SHA256 with the server secret
            expected_hash = hmac.new(
                settings.effective_jwt_secret.encode("utf-8"), raw_key.encode("utf-8"), hashlib.sha256
            ).hexdigest()

            assert verified_key.key_hash == expected_hash

            # Verify that plain SHA256 does NOT match the stored hash
            plain_sha256 = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
            assert verified_key.key_hash != plain_sha256


class TestListenerTokenAPI:
    @pytest.mark.anyio
    async def test_provision_listener_token_success(self, setup_db):
        from httpx import AsyncClient
        from sqlalchemy import select

        from portal.database import UsageMetric, create_api_key, create_event, get_session

        async with get_session() as session:
            event = await create_event(session, slug="api-test-event", display_name="API Test Event")
            api_key, raw_key = await create_api_key(session, event.id, "Test Key")

        async with _client() as client:
            response = await client.post("/api/v1/tokens/listener", headers={"Authorization": f"Bearer {raw_key}"})
            assert response.status_code == 201
            data = response.json()
            assert "token" in data
            assert isinstance(data["token"], str)

        # Verify usage metric was logged
        async with get_session() as session:
            stmt = select(UsageMetric).where(
                UsageMetric.event_id == event.id, UsageMetric.metric_name == "listener_token_issued"
            )
            result = await session.execute(stmt)
            metric = result.scalar_one_or_none()
            assert metric is not None
            assert metric.value == 1

    @pytest.mark.anyio
    async def test_provision_listener_token_invalid_key(self, setup_db):
        from httpx import AsyncClient

        from portal.database import create_api_key, create_event, get_session

        async with get_session() as session:
            event = await create_event(session, slug="api-test-event-invalid", display_name="API Test Event Invalid")
            api_key, raw_key = await create_api_key(session, event.id, "Test Key")

            # Revoke the key
            api_key.active = False
            await session.commit()

        async with _client() as client:
            # Test revoked key
            response1 = await client.post("/api/v1/tokens/listener", headers={"Authorization": f"Bearer {raw_key}"})
            assert response1.status_code == 401
            assert response1.json() == {"detail": "Invalid API Key"}

            # Test fake key
            response2 = await client.post(
                "/api/v1/tokens/listener", headers={"Authorization": "Bearer vb_fakekeythatdoesntexist"}
            )
            assert response2.status_code == 401
            assert response2.json() == {"detail": "Invalid API Key"}

            # Response bodies must be identical for revoked and non-existent keys
            assert response1.json() == response2.json()

    @pytest.mark.anyio
    async def test_provision_listener_token_missing_header(self, setup_db):
        from httpx import AsyncClient

        async with _client() as client:
            response = await client.post("/api/v1/tokens/listener")
            assert response.status_code == 401
            assert response.json() == {"detail": "Missing or invalid Bearer token"}

            response = await client.post("/api/v1/tokens/listener", headers={"Authorization": "Basic something"})
            assert response.status_code == 401
            assert response.json() == {"detail": "Missing or invalid Bearer token"}

    @pytest.mark.anyio
    async def test_provision_listener_token_rate_limit(self, setup_db):
        from portal.rate_limit import _rates

        _rates.clear()
        from httpx import AsyncClient

        from portal.database import create_api_key, create_event, get_session

        async with get_session() as session:
            event = await create_event(session, slug="api-test-event-rate", display_name="API Test Event Rate")
            api_key, raw_key = await create_api_key(session, event.id, "Test Key Rate")

        async with _client() as client:
            # Hit the endpoint 60 times, should all be 201 (since max_requests=60)
            for _ in range(60):
                response = await client.post("/api/v1/tokens/listener", headers={"Authorization": f"Bearer {raw_key}"})
                assert response.status_code == 201

            # The 61st request should be rate limited
            response = await client.post("/api/v1/tokens/listener", headers={"Authorization": f"Bearer {raw_key}"})
            assert response.status_code == 429
            assert response.json() == {"detail": "Too many requests"}

    @pytest.mark.anyio
    async def test_listener_token_cross_event_ws_captions_rejected(self, setup_db):
        """A listener JWT scoped to event-a must not be accepted on event-b's captions WS"""
        import os

        from httpx import ASGITransport, AsyncClient
        from starlette.testclient import TestClient

        from portal.auth import create_listener_token
        from portal.config import settings

        os.environ["BOOTH_ACCESS_TOKEN"] = "test-booth-token"
        settings.booth_access_token = "test-booth-token"

        try:
            # Mint a listener token scoped to event-a
            token_event_a = create_listener_token(event_slug="event-a")

            from fastapi_app import app as fastapi_app

            tc = TestClient(app=fastapi_app)
            from starlette.websockets import WebSocketDisconnect

            booth_id_event_b = "event-b-english"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with tc.websocket_connect(
                    f"/ws/captions/{booth_id_event_b}?token={token_event_a}",
                ) as ws:
                    ws.receive_text()
            assert exc_info.value.code == 4003
        finally:
            os.environ["BOOTH_ACCESS_TOKEN"] = ""
            settings.booth_access_token = ""

    @pytest.mark.anyio
    async def test_listener_token_correct_event_ws_captions_accepted(self, setup_db):
        """A listener JWT scoped to event-a is accepted on event-a's captions WS."""
        import os

        from starlette.testclient import TestClient

        from portal.auth import create_listener_token
        from portal.config import settings

        os.environ["BOOTH_ACCESS_TOKEN"] = "test-booth-token"
        settings.booth_access_token = "test-booth-token"

        try:
            token_event_a = create_listener_token(event_slug="event-a")

            from fastapi_app import app as fastapi_app

            tc = TestClient(app=fastapi_app)
            booth_id_event_a = "event-a-english"
            with tc.websocket_connect(
                f"/ws/captions/{booth_id_event_a}?token={token_event_a}",
            ) as ws:
                # Connection accepted — no exception raised, just disconnect cleanly
                ws.close()
        finally:
            os.environ["BOOTH_ACCESS_TOKEN"] = ""
            settings.booth_access_token = ""

    @pytest.mark.anyio
    async def test_listener_token_rejected_from_booth_management_ws(self, setup_db):
        """Listener tokens must be rejected from /ws/booth/{booth_id} entirely."""
        import os

        from starlette.testclient import TestClient

        from portal.auth import create_listener_token
        from portal.config import settings

        os.environ["BOOTH_ACCESS_TOKEN"] = "test-booth-token"
        settings.booth_access_token = "test-booth-token"

        try:
            token = create_listener_token(event_slug="event-a")

            from fastapi_app import app as fastapi_app

            tc = TestClient(app=fastapi_app)
            from starlette.websockets import WebSocketDisconnect

            with pytest.raises(WebSocketDisconnect) as exc_info:
                with tc.websocket_connect(
                    f"/ws/booth/event-a-english?token={token}",
                ) as ws:
                    ws.receive_text()
            assert exc_info.value.code == 4003
        finally:
            os.environ["BOOTH_ACCESS_TOKEN"] = ""
            settings.booth_access_token = ""


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        "/admin/",
        "/admin/events/",
        "/admin/users/",
        "/admin/events/{event}/rooms/",
        "/admin/events/{event}/rooms/{room}/booths/",
    ],
)
async def test_admin_list_pages_have_no_inline_styles(path, admin_cookie, seed_event):
    import re

    event, room, _ = seed_event

    async with _client() as c:
        resp = await c.get(path.format(event=event.id, room=room.id), cookies=admin_cookie)

    assert resp.status_code == 200
    assert not re.search(rb"\sstyle\s*=", resp.content, re.IGNORECASE)


async def _seed_users_with_join_dates():
    from portal.database import create_user, get_session

    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with get_session() as s:
        for i, email in enumerate(["oldest@example.com", "middle@example.com", "newest@example.com"]):
            user = await create_user(s, email=email, display_name=email.split("@")[0])
            user.created_at = base + timedelta(days=i)
        await s.flush()


@pytest.mark.anyio
async def test_user_list_defaults_to_newest_first(admin_cookie):
    import re

    await _seed_users_with_join_dates()

    async with _client() as c:
        resp = await c.get("/admin/users/", cookies=admin_cookie)

    assert resp.status_code == 200
    body = resp.text
    assert body.index("newest@example.com") < body.index("middle@example.com") < body.index("oldest@example.com")
    # Joined header shows the descending indicator and toggles to ascending on click.
    assert re.search(r'<a href="\?sort_by=created_at&sort_order=asc[^"]*" class="sort-link">', body)
    assert re.search(r'Joined\s*<span class="sort-indicator">▼</span>', body)


@pytest.mark.anyio
async def test_user_list_explicit_ascending_sort_still_works(admin_cookie):
    import re

    await _seed_users_with_join_dates()

    async with _client() as c:
        resp = await c.get("/admin/users/?sort_by=created_at&sort_order=asc", cookies=admin_cookie)

    assert resp.status_code == 200
    body = resp.text
    assert body.index("oldest@example.com") < body.index("middle@example.com") < body.index("newest@example.com")
    # Header flips to the ascending indicator and the next click goes back to descending.
    assert re.search(r'Joined\s*<span class="sort-indicator">▲</span>', body)
    assert re.search(r'<a href="\?sort_by=created_at&sort_order=desc[^"]*" class="sort-link">', body)


@pytest.mark.anyio
async def test_user_list_sort_links_encode_the_search_term(admin_cookie):
    from portal.database import create_user, get_session

    async with get_session() as s:
        await create_user(s, email="rnd@example.com", display_name="Team %26 a&b# R&D")

    async with _client() as c:
        resp = await c.get("/admin/users/", params={"search": "%26 a&b#"}, cookies=admin_cookie)

    assert resp.status_code == 200
    assert 'href="?sort_by=email&sort_order=asc&search=%2526%20a%26b%23&limit=' in resp.text
    assert "&search=%26 a&amp;b#" not in resp.text


@pytest.mark.anyio
async def test_user_list_only_marks_the_active_sort_column(admin_cookie):
    import re

    await _seed_users_with_join_dates()

    async with _client() as c:
        resp = await c.get("/admin/users/", cookies=admin_cookie)

    assert resp.status_code == 200
    active = re.findall(r'<span class="sort-indicator">[▲▼]</span>', resp.text)
    assert active == ['<span class="sort-indicator">▼</span>']


@pytest.mark.anyio
async def test_user_list_orders_same_join_time_by_newest_id(admin_cookie):
    from portal.database import create_user, get_session

    same_moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    emails = ["tie-a@example.com", "tie-b@example.com", "tie-c@example.com"]
    async with get_session() as s:
        for email in emails:
            user = await create_user(s, email=email, display_name=email.split("@")[0])
            user.created_at = same_moment
        await s.flush()

    async with _client() as c:
        resp = await c.get("/admin/users/", cookies=admin_cookie)

    assert resp.status_code == 200
    body = resp.text
    # Created in a-b-c order, so ids ascend a-b-c; newest-first means c-b-a.
    assert body.index("tie-c@example.com") < body.index("tie-b@example.com") < body.index("tie-a@example.com")


@pytest.mark.anyio
@pytest.mark.parametrize("sort_field", ["__repr__", "unknown_field"])
async def test_user_list_unsupported_sort_by_falls_back_to_default_ordering(admin_cookie, sort_field):
    await _seed_users_with_join_dates()

    async with _client() as c:
        resp = await c.get(f"/admin/users/?sort_by={sort_field}", cookies=admin_cookie)

    assert resp.status_code == 200
    body = resp.text
    assert body.index("newest@example.com") < body.index("middle@example.com") < body.index("oldest@example.com")


@pytest.mark.anyio
async def test_user_list_valid_sort_by_orders_correctly(admin_cookie):
    await _seed_users_with_join_dates()

    async with _client() as c:
        resp = await c.get("/admin/users/?sort_by=email&sort_order=asc", cookies=admin_cookie)

    assert resp.status_code == 200
    body = resp.text
    assert body.index("middle@example.com") < body.index("newest@example.com") < body.index("oldest@example.com")


@pytest.mark.anyio
async def test_user_list_badge_shows_total_across_pages(admin_cookie):
    from portal.database import create_user, get_session

    async with get_session() as s:
        for i in range(3):
            await create_user(s, email=f"user{i}@example.com", display_name=f"User {i}")

    async with _client() as c:
        resp = await c.get("/admin/users/?limit=2", cookies=admin_cookie)

    assert resp.status_code == 200
    # 3 seeded users plus the fixture's own administrator row.
    assert '<span class="ul-count">4 users</span>' in resp.text
    assert "displayed" not in resp.text


@pytest.mark.anyio
async def test_user_list_badge_uses_singular_for_one_user(admin_cookie):
    from portal.database import create_user, get_session

    async with get_session() as s:
        await create_user(s, email="solo@example.com", display_name="Solo")

    async with _client() as c:
        resp = await c.get("/admin/users/", cookies=admin_cookie)

    assert resp.status_code == 200
    # The fixture's administrator row plus the one seeded user: plural "users".
    assert '<span class="ul-count">2 users</span>' in resp.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        "/admin/setup",
        "/admin/events/{event}/setup/rooms",
        "/admin/events/{event}/setup/invite",
        "/admin/events/{event}/rooms/new",
        "/admin/events/{event}/rooms/{room}/setup",
    ],
)
async def test_setup_wizard_pages_have_no_inline_styles(path, admin_cookie, seed_event):
    import re

    event, room, _ = seed_event

    async with _client() as c:
        resp = await c.get(path.format(event=event.id, room=room.id), cookies=admin_cookie)

    assert resp.status_code == 200
    assert not re.search(rb"\sstyle\s*=", resp.content, re.IGNORECASE)


@pytest.mark.anyio
async def test_event_detail_listener_link_has_copy_button(admin_cookie, seed_event):
    from portal.database import get_session

    event, _, _ = seed_event
    async with get_session() as s:
        db_event = await s.get(type(event), event.id)
        db_event.listener_join_code = "ROOM42"

    async with _client() as c:
        resp = await c.get(f"/admin/events/{event.id}/", cookies=admin_cookie)

    assert resp.status_code == 200
    assert 'id="listener-link"' in resp.text
    assert 'data-copy-target="listener-link"' in resp.text


@pytest.mark.anyio
async def test_admin_pages_have_a_toast_live_region(admin_cookie, seed_event):
    """The copy-to-clipboard success/failure feedback in admin.js needs the
    aria-live toast container from admin/base.html on every admin page."""
    event, _, _ = seed_event

    async with _client() as c:
        resp = await c.get(f"/admin/events/{event.id}/", cookies=admin_cookie)

    assert resp.status_code == 200
    assert 'id="toast-container"' in resp.text
    assert 'aria-live="polite"' in resp.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        "/admin/events/{event}/",
        "/admin/events/{event}/team/",
        "/admin/events/{event}/api-settings/",
        "/admin/events/{event}/rooms/{room}/booths/{booth}/",
        "/admin/events/{event}/rooms/{room}/",
        "/admin/events/{event}/rooms/{room}/transcripts/",
        "/admin/users/{user}/",
    ],
)
async def test_admin_detail_pages_have_no_inline_styles(path, admin_cookie, seed_event):
    import re

    from portal.auth import hash_password
    from portal.database import create_user, get_session

    event, room, booth = seed_event
    async with get_session() as s:
        user = await create_user(
            s,
            email="detail@test.com",
            display_name="Detail User",
            password_hash=hash_password("securepass123"),
            email_verified=True,
        )

    async with _client() as c:
        resp = await c.get(
            path.format(event=event.id, room=room.id, booth=booth.id, user=user.id),
            cookies=admin_cookie,
        )

    assert resp.status_code == 200
    # The API key modals keep style="display: none", which admin.js toggles.
    body = resp.content.replace(b'style="display: none;"', b"")
    assert not re.search(rb"\sstyle\s*=", body, re.IGNORECASE)


@pytest.mark.anyio
@pytest.mark.parametrize("seed_accounts", [False, True], ids=["empty", "all-statuses"])
async def test_developer_accounts_page_has_no_inline_styles(seed_accounts):
    import re

    from portal.auth import create_user_token, hash_password
    from portal.database import create_user, get_session
    from portal.models import DeveloperAccount

    async with get_session() as s:
        admin = await create_user(
            s, email="super@test.com", display_name="Super", password_hash=hash_password("securepass123")
        )
        admin.is_admin = True
        if seed_accounts:
            for status in ("pending", "approved", "suspended", "rejected"):
                applicant = await create_user(
                    s,
                    email=f"{status}@test.com",
                    display_name=status,
                    password_hash=hash_password("securepass123"),
                )
                s.add(DeveloperAccount(user_id=applicant.id, status=status, organization_name=f"{status} org"))
        await s.commit()
        admin_id, admin_email = admin.id, admin.email

    cookie = {"user_token": create_user_token(user_id=admin_id, email=admin_email, is_admin=True)}
    async with _client() as c:
        resp = await c.get("/admin/developer-accounts", cookies=cookie)

    assert resp.status_code == 200
    if seed_accounts:
        # Every status branch rendered, so the assertion below covers all of them.
        for label in (b"Approve", b"Reject", b"Suspend", b"Restore"):
            assert label in resp.content
    else:
        assert b"No developer applications" in resp.content
    assert not re.search(rb"\sstyle\s*=", resp.content, re.IGNORECASE)


MEMBER_FORMS = [
    ("/admin/events/{event}/setup/invite", "event_owner"),
    ("/admin/events/{event}/members/", "event_owner"),
    ("/admin/events/{event}/rooms/{room}/members/", "room_coordinator"),
    ("/admin/events/{event}/rooms/{room}/booths/{booth}/members/", "interpreter"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("path", "role"), MEMBER_FORMS)
@pytest.mark.parametrize(
    "email",
    ["testuser", "user@", "a@b", "@example.com", "user@@example.com", "us er@example.com", "x" * 320 + "@example.com"],
)
async def test_member_forms_reject_invalid_email(path, role, email, admin_cookie, seed_event):
    """#1239: a bad address used to reach User._validate_email and return a 500."""
    event, room, booth = seed_event
    async with get_session() as s:
        users_before = await s.scalar(select(func.count(User.id)))

    async with _client() as c:
        resp = await c.post(
            path.format(event=event.id, room=room.id, booth=booth.id),
            data={"email": email, "role": role},
            cookies=admin_cookie,
        )
        if resp.status_code == 303:
            assert resp.headers["location"].endswith("?error=invalid_email")
            resp = await c.get(resp.headers["location"], cookies=admin_cookie)

    assert resp.status_code in (200, 400)
    assert "Enter a valid email address." in resp.text
    async with get_session() as s:
        assert await s.scalar(select(func.count(User.id))) == users_before


@pytest.mark.anyio
@pytest.mark.parametrize(("path", "role"), MEMBER_FORMS)
async def test_member_forms_still_add_valid_email(path, role, admin_cookie, seed_event):
    event, room, booth = seed_event
    async with _client() as c:
        resp = await c.post(
            path.format(event=event.id, room=room.id, booth=booth.id),
            data={"email": "  New.Person@Example.com ", "role": role},
            cookies=admin_cookie,
        )

    assert resp.status_code == 303
    assert "error=" not in resp.headers["location"]
    async with get_session() as s:
        user = await get_user_by_email(s, "new.person@example.com")
        assert user is not None
        if "/booths/" in path:
            memberships = await list_memberships_for_booth(s, booth.id)
        elif "/rooms/" in path:
            memberships = await list_memberships_for_room(s, room.id)
        else:
            memberships = await list_memberships_for_event(s, event.id)
        assert any(m.user_id == user.id and m.role == role for m in memberships)
