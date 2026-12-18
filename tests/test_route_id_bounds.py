"""A URL id no database column can hold answers 404, not 500 (#1588).

FastAPI parses ``*_id: int`` with Python's unbounded int, so a long URL number reaches the
first query, overflows the 64-bit column and surfaces as an Internal Server Error. Such an
id can never name a row, so it must answer like any other unknown id.
"""

from __future__ import annotations

import os

os.environ["BOOTH_ACCESS_TOKEN"] = ""

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi_app import app
from portal.auth import create_user_token, hash_password
from portal.booth_identity import is_unstorable_id
from portal.database import (
    configure,
    create_booth,
    create_event,
    create_room,
    create_user,
    dispose,
    get_session,
    init_db,
    set_event_membership,
)
from portal.models import Room

TOO_LARGE = str(2**63)  # one past the largest 64-bit INTEGER
TOO_SMALL = str(-(2**63) - 1)  # one past the smallest
LARGEST = str(2**63 - 1)


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")


@pytest.fixture
async def seeded():
    async with get_session() as session:
        admin = await create_user(
            session,
            email="admin@example.com",
            display_name="Admin",
            password_hash=hash_password("admin-pass"),
            is_admin=True,
        )
        event = await create_event(session, slug="testcon", display_name="TestCon 2026")
        room = await create_room(session, event_id=event.id, display_name="Main Hall")
        await create_booth(session, event_id=event.id, room_id=room.id, language_code="en", language_name="English")
    cookies = {"user_token": create_user_token(user_id=admin.id, email="admin@example.com", is_admin=True)}
    return {"event": event, "room": room, "cookies": cookies}


class TestIsUnstorableId:
    @pytest.mark.anyio
    @pytest.mark.parametrize("value", ["0", "42", LARGEST, str(-(2**63)), "+7", "-7"])
    async def test_values_an_integer_column_can_hold(self, value):
        assert is_unstorable_id(value) is False

    @pytest.mark.anyio
    @pytest.mark.parametrize("value", [TOO_LARGE, TOO_SMALL, "+" + TOO_LARGE, "9" * 40])
    async def test_values_no_integer_column_can_hold(self, value):
        assert is_unstorable_id(value) is True

    @pytest.mark.anyio
    @pytest.mark.parametrize("value", ["", "testcon", "5.0", "1e30", "12a", " 5", "5 "])
    async def test_text_that_is_not_an_integer(self, value):
        assert is_unstorable_id(value) is False


class TestOversizedPathIds:
    @pytest.mark.anyio
    @pytest.mark.parametrize("value", [TOO_LARGE, TOO_SMALL, "+" + TOO_LARGE])
    async def test_reported_pages_answer_404(self, seeded, value):
        """The URLs in the issue's table, all of which returned 500 before the guard."""
        paths = [
            f"/admin/events/{value}/",
            f"/admin/events/{value}/usage/",
            f"/admin/events/{value}/attendance/",
            f"/admin/events/1/rooms/{value}/",
            f"/admin/users/{value}/",
            f"/workspace/events/{seeded['event'].id}/rooms/{value}/",
        ]
        async with _client() as c:
            for path in paths:
                response = await c.get(path, cookies=seeded["cookies"])
                assert response.status_code == 404, f"{path} -> {response.status_code}"

    @pytest.mark.anyio
    async def test_event_owner_workspace_page_answers_404(self, seeded):
        async with get_session() as session:
            owner = await create_user(session, email="owner@example.com", display_name="Owner")
            await set_event_membership(session, user_id=owner.id, event_id=seeded["event"].id, role="event_owner")
        cookies = {"user_token": create_user_token(user_id=owner.id, email="owner@example.com")}
        async with _client() as c:
            response = await c.get(f"/workspace/events/{seeded['event'].id}/rooms/{TOO_LARGE}/", cookies=cookies)
        assert response.status_code == 404

    @pytest.mark.anyio
    async def test_a_missing_id_inside_the_range_still_answers_404(self, seeded):
        async with _client() as c:
            response = await c.get("/admin/events/999999/", cookies=seeded["cookies"])
        assert response.status_code == 404

    @pytest.mark.anyio
    async def test_an_existing_page_still_renders(self, seeded):
        async with _client() as c:
            response = await c.get(f"/admin/events/{seeded['event'].id}/", cookies=seeded["cookies"])
        assert response.status_code == 200


class TestBySlugRoomLookup:
    """``room_id`` is text there, because it also carries Eventyay's string room ids."""

    @pytest.mark.anyio
    @pytest.mark.parametrize("value", [TOO_LARGE, TOO_SMALL, "+" + TOO_LARGE])
    async def test_an_id_no_column_can_hold_answers_404(self, seeded, value):
        for query in ("", "?by=id"):
            async with _client() as c:
                response = await c.get(
                    f"/admin/events/by-slug/testcon/rooms/{value}/{query}", cookies=seeded["cookies"]
                )
            assert response.status_code == 404, f"{query or '(default)'} -> {response.status_code}"

    @pytest.mark.anyio
    async def test_a_long_external_id_still_resolves(self, seeded):
        """The column holds strings, so a value too large for an integer is still a valid id."""
        room_id = seeded["room"].id
        async with get_session() as session:
            room = await session.get(Room, room_id)
            room.eventyay_room_id = TOO_LARGE
            await session.commit()

        async with _client() as c:
            for url in (
                f"/admin/events/by-slug/testcon/rooms/{TOO_LARGE}/",
                f"/admin/events/by-slug/testcon/rooms/{TOO_LARGE}/?by=external",
                f"/admin/events/by-slug/testcon/rooms/by-eventyay/{TOO_LARGE}/",
            ):
                response = await c.get(url, cookies=seeded["cookies"])
                assert response.status_code == 303, f"{url} -> {response.status_code}"
                assert f"/workspace/events/{seeded['event'].id}/rooms/{room_id}/" in response.headers["location"]

    @pytest.mark.anyio
    async def test_an_id_inside_the_range_still_redirects(self, seeded):
        async with _client() as c:
            response = await c.get(
                f"/admin/events/by-slug/testcon/rooms/{seeded['room'].id}/", cookies=seeded["cookies"]
            )
        assert response.status_code == 303


class TestOtherRouters:
    """The same id is reachable through the other routers that serve room and event pages."""

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "path",
        [
            pytest.param("/overlay/testcon/{id}/en", id="overlay"),
            pytest.param("/overlay/testcon/{id}/en/session", id="overlay-session"),
            pytest.param("/listener/testcon/rooms/{id}/audio-delay", id="listener-audio-delay"),
            pytest.param("/interpreter/testcon/{id}/en", id="interpreter"),
            pytest.param("/admin/events/{id}/rooms/1/analysis/", id="analysis"),
            pytest.param("/admin/events/1/rooms/{id}/analysis/", id="analysis-room"),
            pytest.param("/admin/events/{id}/rooms/1/program-ingest", id="program-ingest"),
            pytest.param("/admin/events/1/rooms/{id}/meeting-source", id="meeting-source"),
            pytest.param("/admin/events/{id}/youtube", id="youtube"),
        ],
    )
    async def test_pages_outside_the_admin_router_answer_404(self, seeded, path):
        async with _client() as c:
            response = await c.get(path.format(id=TOO_LARGE), cookies=seeded["cookies"])
        assert response.status_code == 404

    @pytest.mark.anyio
    async def test_a_mutation_route_answers_404(self, seeded):
        async with _client() as c:
            response = await c.delete(f"/api/events/testcon/rooms/{TOO_LARGE}/booths/en", cookies=seeded["cookies"])
        assert response.status_code == 404

    @pytest.mark.anyio
    async def test_the_overlay_still_serves_a_real_room(self, seeded):
        """A real room id is unaffected, so the guard does not over-trigger."""
        async with _client() as c:
            response = await c.get(f"/overlay/testcon/{seeded['room'].id}/en", cookies=seeded["cookies"])
        assert response.status_code == 200
