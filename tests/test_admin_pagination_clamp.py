"""Clamp ``page`` on `/admin/` and `/mission-control/` the way `/admin/events/` already does.

Both handlers took `page` as-is and passed it into the pagination template and into
``offset = (page - 1) * limit``. With ``page=-1`` or ``page=0`` the label read
``Page -1 of 2`` or ``Page 0 of 2``, and the SQL layer saw a negative offset.
Sibling handlers `admin_event_list` and `admin_users` already clamp with
``page = min(max(page, 1), total_pages)``; this module locks that shape in for the
two dashboards too.
"""

from __future__ import annotations

import os

os.environ["BOOTH_ACCESS_TOKEN"] = ""

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi_app import app
from portal.auth import create_user_token, hash_password
from portal.database import (
    configure,
    create_event,
    create_user,
    dispose,
    get_session,
    init_db,
)


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
async def admin_with_events():
    """One admin and 25 seeded events so ``total_pages == 2`` on both dashboards."""
    async with get_session() as session:
        admin = await create_user(
            session,
            email="admin@example.com",
            display_name="Admin",
            password_hash=hash_password("test-admin-pass"),
            is_admin=True,
        )
        for index in range(25):
            await create_event(
                session,
                slug=f"event-{index:02d}",
                display_name=f"Event {index:02d}",
            )
    token = create_user_token(user_id=admin.id, email="admin@example.com", is_admin=True)
    return {"user_token": token}


def _client():
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    ["/admin/", "/mission-control/"],
    ids=["admin-dashboard", "mission-control-list"],
)
@pytest.mark.parametrize("page", [-1, 0], ids=["negative", "zero"])
async def test_dashboards_clamp_page_to_one(admin_with_events, path, page):
    """``page<=0`` on either dashboard renders page 1, not a `Page -1 of 2` label."""
    async with _client() as client:
        resp = await client.get(path, params={"page": page}, cookies=admin_with_events)

    assert resp.status_code == 200, resp.text
    body = resp.text
    assert "Page 1 of" in body, f"{path} did not fall back to page 1 for page={page}"
    assert "Page -1 of" not in body
    assert "Page 0 of" not in body
    assert "?page=-1" not in body
    assert "?page=0" not in body
