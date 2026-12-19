"""An ID in the URL that no INTEGER column can hold is answered like any other missing ID."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi_app import app
from portal.auth import create_user_token
from portal.database import configure, create_event, create_room, create_user, dispose, get_session, init_db
from portal.models import EventMembership

MAX_ID = 2**63 - 1
TOO_BIG = MAX_ID + 1


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
async def seeded():
    async with get_session() as session:
        admin = await create_user(session, email="admin@example.com", display_name="Admin", is_admin=True)
        owner = await create_user(session, email="owner@example.com", display_name="Owner")
        event = await create_event(session, slug="conf", display_name="Conf")
        session.add(EventMembership(user_id=owner.id, event_id=event.id, role="event_owner"))
        # An Eventyay room ID is text, so it may be a number no INTEGER column could hold.
        await create_room(session, event_id=event.id, display_name="Hall", eventyay_room_id=str(TOO_BIG))
        await session.commit()
        return {
            "event": event.id,
            "admin": {"user_token": create_user_token(user_id=admin.id, email="admin@example.com")},
            "owner": {"user_token": create_user_token(user_id=owner.id, email="owner@example.com")},
        }


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        "/admin/events/{big}/",
        "/admin/events/{big}/usage/",
        "/admin/events/{big}/attendance/",
        "/admin/events/{event}/rooms/{big}/",
        "/admin/users/{big}/",
    ],
)
async def test_admin_page_with_an_out_of_range_id_is_not_found(seeded, path):
    async with _client() as http:
        response = await http.get(path.format(big=TOO_BIG, event=seeded["event"]), cookies=seeded["admin"])
    assert response.status_code == 404


@pytest.mark.anyio
async def test_workspace_page_with_an_out_of_range_id_is_not_found(seeded):
    async with _client() as http:
        response = await http.get(f"/workspace/events/{seeded['event']}/rooms/{TOO_BIG}/", cookies=seeded["owner"])
    assert response.status_code == 404


@pytest.mark.anyio
async def test_the_largest_id_a_column_can_hold_still_reaches_the_page(seeded):
    async with _client() as http:
        missing = await http.get(f"/admin/events/{MAX_ID}/", cookies=seeded["admin"])
        found = await http.get(f"/admin/events/{seeded['event']}/", cookies=seeded["admin"])
    assert missing.status_code == 404
    assert found.status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize(
    "event_id",
    [
        f"-{TOO_BIG + 1}",
        f"+{TOO_BIG}",
        f"%20{TOO_BIG}",
        f"%C2%A0{TOO_BIG}%C2%A0",
        f"{TOO_BIG:_}",
        f"{TOO_BIG}.0",
        f"000{TOO_BIG}",
        "9" * 5000,
    ],
    ids=[
        "negative",
        "plus-sign",
        "leading-space",
        "no-break-spaces",
        "underscores",
        "decimal-point",
        "leading-zeros",
        "5000-digits",
    ],
)
async def test_every_spelling_of_an_out_of_range_id_is_not_found(seeded, event_id):
    async with _client() as http:
        response = await http.get(f"/admin/events/{event_id}/", cookies=seeded["admin"])
    assert response.status_code == 404


@pytest.mark.anyio
async def test_a_text_id_made_of_many_digits_still_resolves(seeded):
    async with _client() as http:
        response = await http.get(
            f"/admin/events/by-slug/conf/rooms/{TOO_BIG}/?by=eventyay", cookies=seeded["admin"], follow_redirects=False
        )
    assert response.status_code == 303
    assert f"/events/{seeded['event']}/rooms/" in response.headers["location"]
