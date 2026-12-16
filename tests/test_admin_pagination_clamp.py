"""Regression test for #1489: admin /mission-control/ must clamp out-of-range page params.

Without the clamp, requesting ?page=999 computes an out-of-range offset and shows an empty page
instead of clamping back to the last valid page. Mirrors the existing correct clamp in
admin_event_list (admin.py:884).
"""

from __future__ import annotations

import os
import re

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi_app import app
from portal.auth import create_user_token
from portal.database import configure, create_user, dispose, get_session, init_db
from portal.database import create_event as db_create_event

EVENT_COUNT = 25  # more than limit=20 so there are 2 pages
DB_FILE = f"clamp_test_{os.getpid()}.db"


@pytest.fixture(autouse=True)
async def setup_db():
    configure(f"sqlite+aiosqlite:///{DB_FILE}")
    await init_db()
    yield
    await dispose()


def cookies_for(user_id: int, email: str, is_admin: bool = False) -> dict[str, str]:
    return {"user_token": create_user_token(user_id=user_id, email=email, is_admin=is_admin)}


async def make_admin(email: str) -> int:
    async with get_session() as session:
        user = await create_user(
            session,
            email=email,
            display_name="Admin",
            password_hash="x",
            email_verified=True,
            is_admin=True,
        )
        return user.id


async def seed_events(count: int, admin_id: int, prefix: str) -> None:
    async with get_session() as session:
        for i in range(count):
            await db_create_event(
                session,
                slug=f"{prefix}-{i}",
                display_name=f"{prefix} Event {i}",
                owner_user_id=admin_id,
            )
        await session.commit()


async def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.anyio
async def test_mission_control_clamps_out_of_range_page():
    admin_id = await make_admin("mc-admin@example.com")
    await seed_events(EVENT_COUNT, admin_id, "mc")
    jar = cookies_for(admin_id, "mc-admin@example.com", True)

    async with await client() as c:
        out_of_range = await c.get("/mission-control/?page=999", cookies=jar)
        last_page = await c.get("/mission-control/?page=2", cookies=jar)

    assert out_of_range.status_code == 200
    assert last_page.status_code == 200

    # Clamping maps page=999 to the last valid page (total_pages == 2 here), so it must render
    # identically to an explicit request for the last page (page=2). An unclamped page would
    # compute a huge offset and show an empty list; clamping to page 1 would show mc Event 0.
    def clean(t: str) -> str:
        return re.sub(r'<meta name="csrf-token" content="[^"]*" />', "", t)

    assert clean(out_of_range.text) == clean(last_page.text)
    assert "mc Event 20" in out_of_range.text  # first event on the last page
    assert "mc Event 0" not in out_of_range.text  # not clamped to page 1


@pytest.mark.anyio
async def test_admin_dashboard_does_not_crash_on_out_of_range_page():
    admin_id = await make_admin("dash-admin@example.com")
    await seed_events(EVENT_COUNT, admin_id, "dash")
    jar = cookies_for(admin_id, "dash-admin@example.com", True)

    async with await client() as c:
        out_of_range = await c.get("/admin/?page=999", cookies=jar, follow_redirects=True)

    # Should not 500 from a bad offset; lands on a rendered page (legacy /admin/ redirects to /workspace/).
    assert out_of_range.status_code == 200
