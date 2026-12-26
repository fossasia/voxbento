"""Oversized integer path parameters return 404, not 500 (#1588)."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from portal.auth import create_user_token, hash_password
from portal.database import configure, dispose, init_db

# One digit past the 64-bit signed maximum.
OVERFLOW_ID = 9_223_372_036_854_775_808
NORMAL_MISSING_ID = 999_999_999

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
async def _db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture()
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
    token = create_user_token(user_id=user.id, email="admin@example.com", is_admin=True)
    return {"user_token": token}


def _client():
    from fastapi_app import app

    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


# --- Admin HTML routes -------------------------------------------------------


ADMIN_PATHS = [
    "/admin/events/{id}/",
    "/admin/events/{id}/usage/",
    "/admin/events/{id}/attendance/",
    "/admin/events/1/rooms/{id}/",
    "/admin/users/{id}/",
]


@pytest.mark.parametrize("path_template", ADMIN_PATHS)
async def test_overflow_id_returns_404_html(admin_cookie, path_template):
    """An ID exceeding int64 max returns 404, not 500."""
    path = path_template.replace("{id}", str(OVERFLOW_ID))
    async with _client() as client:
        resp = await client.get(path, cookies=admin_cookie, headers={"accept": "text/html"})
    assert resp.status_code == 404


@pytest.mark.parametrize("path_template", ADMIN_PATHS[:1])
async def test_normal_missing_id_also_returns_404(admin_cookie, path_template):
    """Sanity: a valid-range ID that doesn't exist still returns 404."""
    path = path_template.replace("{id}", str(NORMAL_MISSING_ID))
    async with _client() as client:
        resp = await client.get(path, cookies=admin_cookie, headers={"accept": "text/html"})
    assert resp.status_code == 404


# --- API (JSON) routes --------------------------------------------------------


async def test_overflow_id_returns_404_json(admin_cookie):
    """API consumers get a JSON 404 for oversized IDs."""
    async with _client() as client:
        resp = await client.get(
            f"/admin/events/{OVERFLOW_ID}/",
            cookies=admin_cookie,
            headers={"accept": "application/json"},
        )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Not Found"
