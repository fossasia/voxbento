"""Who the by-slug room links answer (#1476).

``/workspace/events/by-slug/{slug}/rooms/{room}`` (and its ``by-eventyay`` and ``/admin/`` twins) sends a
signed-in Admin, event owner or room coordinator to the room page. Everyone else gets the same answer for
a real event as for one that doesn't exist, so the link can't be used to find events or read their ids.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import event as sa_event
from sqlalchemy.engine import Engine

os.environ["BOOTH_ACCESS_TOKEN"] = ""

from fastapi_app import app
from portal.auth import create_user_token
from portal.database import (
    configure,
    create_event,
    create_room,
    create_user,
    dispose,
    get_session,
    init_db,
    set_event_membership,
    set_room_membership,
)
from portal.models import Room
from portal.routers.admin import find_linked_rooms, internal_room_id

SIGN_IN_REQUIRED = "Sign-in required."
NO_ACCESS = "You don't have access to this event."
EVENT_ID_IN_URL = re.compile(r"/events/\d+/")


@dataclass(frozen=True)
class Seed:
    event_id: int
    room_id: int
    other_room_id: int
    twin_event_id: int
    twin_room_id: int
    gone_room_id: int
    tokens: dict[str, str]


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
async def seed() -> Seed:
    """One event with two rooms, two more events that share a display name, and one user per role."""
    async with get_session() as s:
        event = await create_event(s, slug="testcon", display_name="TestCon 2026")
        room = await create_room(s, event_id=event.id, display_name="Main Hall")
        room.eventyay_room_id = "42"
        other_room = await create_room(s, event_id=event.id, display_name="Side Hall")
        first_twin = await create_event(s, slug="meetup-one", display_name="Meetup")
        twin = await create_event(s, slug="meetup-two", display_name="Meetup")
        await create_room(s, event_id=first_twin.id, display_name="Hall")
        twin_room = await create_room(s, event_id=twin.id, display_name="Hall")
        other_event = await create_event(s, slug="elsewhere", display_name="Elsewhere")
        # Deleted (as the Eventyay API does it): the links treat it as an event that doesn't exist.
        gone = await create_event(s, slug="gone", display_name="Gone")
        gone_room = await create_room(s, event_id=gone.id, display_name="Hall")
        gone.deleted_at = datetime.now(timezone.utc)

        admin = await create_user(s, email="admin@example.com", display_name="Admin", is_admin=True)
        owner = await create_user(s, email="owner@example.com", display_name="Owner")
        coordinator = await create_user(s, email="coordinator@example.com", display_name="Coordinator")
        twin_owner = await create_user(s, email="twin-owner@example.com", display_name="Twin owner")
        outsider = await create_user(s, email="outsider@example.com", display_name="Outsider")
        # An organizer with hosting access and an event of their own, but nothing to do with testcon.
        organizer = await create_user(s, email="organizer@example.com", display_name="Organizer")
        organizer.can_host = True
        await set_event_membership(s, user_id=owner.id, event_id=event.id, role="event_owner")
        await set_event_membership(s, user_id=twin_owner.id, event_id=twin.id, role="event_owner")
        await set_event_membership(s, user_id=organizer.id, event_id=other_event.id, role="event_owner")
        await set_event_membership(s, user_id=owner.id, event_id=gone.id, role="event_owner")
        await set_room_membership(s, user_id=coordinator.id, room_id=room.id, role="room_coordinator")
        users = (admin, owner, coordinator, twin_owner, outsider, organizer)
        tokens = {
            user.email.split("@")[0]: create_user_token(user_id=user.id, email=user.email, is_admin=user.is_admin)
            for user in users
        }
        return Seed(event.id, room.id, other_room.id, twin.id, twin_room.id, gone_room.id, tokens)


def _client(token: str | None = None) -> AsyncClient:
    client = AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")
    if token is not None:
        client.cookies.set("user_token", token)
    return client


async def _get(client: AsyncClient, path: str) -> Response:
    return await client.get(path, headers={"accept": "application/json"}, follow_redirects=False)


def _real_links(seed: Seed) -> list[str]:
    """Links to a real event, in every form the routes accept."""
    return [
        f"/workspace/events/by-slug/testcon/rooms/{seed.room_id}",
        f"/workspace/events/by-slug/testcon/rooms/{seed.room_id}/",
        f"/workspace/events/by-slug/testcon/rooms/{seed.room_id}?by=id",
        "/workspace/events/by-slug/testcon/rooms/42",
        "/workspace/events/by-slug/testcon/rooms/by-eventyay/42",
        "/workspace/events/by-slug/TestCon 2026/rooms/by-eventyay/42",
        f"/admin/events/by-slug/testcon/rooms/{seed.room_id}/",
        "/admin/events/by-slug/testcon/rooms/by-eventyay/42",
        # Not plain digits: "²".isdigit() is True but int("²") fails.
        "/workspace/events/by-slug/testcon/rooms/²?by=id",
        "/workspace/events/by-slug/testcon/rooms/²",
        # Too large for a room id: past PostgreSQL's integer, SQLite's, and int()'s digit limit.
        f"/workspace/events/by-slug/testcon/rooms/{2**31}?by=id",
        f"/workspace/events/by-slug/testcon/rooms/{2**63}",
        f"/workspace/events/by-slug/testcon/rooms/{'9' * 5000}",
        # NUL can't be bound as PostgreSQL text.
        "/workspace/events/by-slug/testcon/rooms/by-eventyay/%00",
    ]


def _unknown_links() -> list[str]:
    return [
        "/workspace/events/by-slug/no-such-event/rooms/1",
        "/workspace/events/by-slug/no-such-event/rooms/by-eventyay/42",
        "/admin/events/by-slug/no-such-event/rooms/1/",
        f"/workspace/events/by-slug/no-such-event/rooms/{2**63}",
        "/workspace/events/by-slug/%00/rooms/1",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("who", "detail"),
    [(None, SIGN_IN_REQUIRED), ("outsider", NO_ACCESS)],
    ids=["signed_out", "unrelated_user"],
)
async def test_outsiders_get_one_answer_for_real_and_unknown_events(seed, who, detail):
    token = seed.tokens[who] if who else None
    async with _client(token) as client:
        for path in _real_links(seed) + _unknown_links():
            response = await _get(client, path)
            assert (response.status_code, response.json()) == (403, {"detail": detail}), path
            assert "location" not in response.headers, path


@pytest.mark.anyio
async def test_signed_out_browser_is_sent_to_sign_in_for_real_and_unknown_events(seed):
    """Like every other management page: a browser goes to /login, and the event id is not in the answer."""
    async with _client() as client:
        for path in (f"/workspace/events/by-slug/testcon/rooms/{seed.room_id}", "/workspace/events/by-slug/x/rooms/1"):
            response = await client.get(path, headers={"accept": "text/html"}, follow_redirects=False)
            assert response.status_code == 303, path
            assert response.headers["location"].startswith("/login?next="), path
            assert not EVENT_ID_IN_URL.search(response.headers["location"]), path


@pytest.mark.anyio
async def test_organizer_of_another_event_learns_nothing(seed):
    """Hosting access or another event of their own gives no answer about this one, under /admin or /workspace."""
    async with _client(seed.tokens["organizer"]) as client:
        for path in _real_links(seed) + _unknown_links():
            response = await client.get(path, headers={"accept": "application/json"}, follow_redirects=True)
            assert (response.status_code, response.json()) == (403, {"detail": NO_ACCESS}), path
            # /admin links are first moved to /workspace (307); that hop names only the link itself.
            assert [hop.status_code for hop in response.history] == ([307] if path.startswith("/admin/") else []), path
            for hop in response.history:
                assert hop.headers["location"] == "/workspace/" + path.removeprefix("/admin/"), path


@pytest.mark.anyio
async def test_coordinator_can_follow_a_room_link_beyond_the_first_page(seed):
    async with get_session() as session:
        room = await session.get(Room, seed.room_id)
        earlier = room.created_at - timedelta(days=1)
        session.add_all(
            Room(event_id=seed.event_id, display_name=f"Unassigned {i}", created_at=earlier) for i in range(100)
        )

    async with _client(seed.tokens["coordinator"]) as client:
        result = await client.get(f"/workspace/events/by-slug/testcon/rooms/{seed.room_id}", follow_redirects=True)
        assert result.status_code == 200
        assert result.url.path == "/mission-control/testcon/"
        assert "Main Hall" in result.text
        assert "Unassigned" not in result.text


@pytest.mark.anyio
async def test_coordinator_reaches_their_room_only(seed):
    async with _client(seed.tokens["coordinator"]) as client:
        for path in (
            f"/workspace/events/by-slug/testcon/rooms/{seed.room_id}",
            "/workspace/events/by-slug/TestCon 2026/rooms/by-eventyay/42",
        ):
            # Workspace room pages are for event owners, so coordinators go to Mission Control.
            response = await _get(client, path)
            assert response.status_code == 303, path
            assert response.headers["location"] == "/mission-control/testcon/"
        mission_control = await client.get(response.headers["location"])
        assert mission_control.status_code == 200

        # Under /admin the link stays in /admin, where coordinators can open the room page.
        response = await _get(client, f"/admin/events/by-slug/testcon/rooms/{seed.room_id}")
        assert response.status_code == 303
        assert response.headers["location"] == f"/admin/events/{seed.event_id}/rooms/{seed.room_id}/"
        room_page = await client.get(response.headers["location"])
        assert room_page.status_code == 200

        # Another room of the same event, or a room that doesn't exist, answers like an unknown event.
        for path in (
            f"/workspace/events/by-slug/testcon/rooms/{seed.other_room_id}",
            "/workspace/events/by-slug/testcon/rooms/9999",
            *_unknown_links(),
        ):
            response = await _get(client, path)
            assert (response.status_code, response.json()) == (403, {"detail": NO_ACCESS}), path


@pytest.mark.anyio
async def test_owner_reaches_rooms_of_their_event_only(seed):
    async with _client(seed.tokens["owner"]) as client:
        for path, room_id in (
            (f"/workspace/events/by-slug/testcon/rooms/{seed.room_id}", seed.room_id),
            (f"/workspace/events/by-slug/testcon/rooms/{seed.other_room_id}", seed.other_room_id),
            ("/workspace/events/by-slug/testcon/rooms/by-eventyay/42", seed.room_id),
        ):
            response = await _get(client, path)
            assert response.status_code == 303, path
            assert response.headers["location"] == f"/workspace/events/{seed.event_id}/rooms/{room_id}/"

        # Leading zeros don't change the room, as int() always read them.
        response = await _get(client, f"/workspace/events/by-slug/testcon/rooms/{seed.room_id:011d}")
        assert response.status_code == 303
        assert response.headers["location"] == f"/workspace/events/{seed.event_id}/rooms/{seed.room_id}/"

        # No such room in their event: a number goes to the room page, which reports it; anything
        # it can't look up (not a number, or past the id range) gets a 404 here, never a 500.
        response = await _get(client, "/workspace/events/by-slug/testcon/rooms/9999")
        assert (response.status_code, response.headers["location"]) == (
            303,
            f"/workspace/events/{seed.event_id}/rooms/9999/",
        )
        for room in ("nope", str(2**31), str(2**63), "%00"):
            response = await _get(client, f"/workspace/events/by-slug/testcon/rooms/{room}")
            assert (response.status_code, response.json()) == (404, {"detail": "Room not found."}), room

        # An owner's /admin links are moved to /workspace first, so follow that.
        response = await client.get(
            "/admin/events/by-slug/no-such-event/rooms/1/",
            headers={"accept": "application/json"},
            follow_redirects=True,
        )
        assert [hop.status_code for hop in response.history] == [307]
        assert (response.status_code, response.json()) == (403, {"detail": NO_ACCESS})
        for path in (
            f"/workspace/events/by-slug/meetup-two/rooms/{seed.twin_room_id}",
            f"/workspace/events/by-slug/gone/rooms/{seed.gone_room_id}",
            *_unknown_links(),
        ):
            response = await client.get(path, headers={"accept": "application/json"}, follow_redirects=True)
            assert (response.status_code, response.json()) == (403, {"detail": NO_ACCESS}), path


@pytest.mark.anyio
async def test_admin_reaches_any_room_and_is_told_about_unknown_events(seed):
    async with _client(seed.tokens["admin"]) as client:
        response = await _get(client, f"/workspace/events/by-slug/testcon/rooms/{seed.room_id}")
        assert response.status_code == 303
        assert response.headers["location"] == f"/workspace/events/{seed.event_id}/rooms/{seed.room_id}/"
        response = await _get(client, "/admin/events/by-slug/testcon/rooms/by-eventyay/42")
        assert response.status_code == 303
        assert response.headers["location"] == f"/admin/events/{seed.event_id}/rooms/{seed.room_id}/"

        for path in (*_unknown_links(), f"/workspace/events/by-slug/gone/rooms/{seed.gone_room_id}"):
            response = await _get(client, path)
            assert (response.status_code, response.json()) == (404, {"detail": "Event not found."}), path


@pytest.mark.anyio
async def test_shared_display_name_finds_the_event_that_has_the_room(seed):
    """Display names aren't unique: the link goes to the matching event the person may manage."""
    async with _client(seed.tokens["twin-owner"]) as client:
        response = await _get(client, f"/workspace/events/by-slug/Meetup/rooms/{seed.twin_room_id}")
        assert response.status_code == 303
        assert response.headers["location"] == f"/workspace/events/{seed.twin_event_id}/rooms/{seed.twin_room_id}/"

    async with _client(seed.tokens["admin"]) as client:
        response = await _get(client, f"/workspace/events/by-slug/Meetup/rooms/{seed.twin_room_id}")
        assert response.status_code == 303
        assert response.headers["location"] == f"/workspace/events/{seed.twin_event_id}/rooms/{seed.twin_room_id}/"


class _NoQuery:
    async def scalars(self, statement):
        raise AssertionError(f"queried: {statement}")


@pytest.mark.anyio
@pytest.mark.parametrize("lookup_type", [None, "eventyay"])
async def test_a_nul_room_id_is_never_sent_to_the_database(lookup_type):
    """PostgreSQL text can't hold NUL: binding one would answer 500 for a real event only (SQLite takes it)."""
    assert await find_linked_rooms(_NoQuery(), [1], "\x00", lookup_type) == {}


@pytest.fixture
def refuse_nul():
    """Raise when a query binds text with NUL in it, as asyncpg does on PostgreSQL (SQLite takes it)."""

    def check(conn, cursor, statement, parameters, context, executemany):
        if "\\x00" in repr(parameters):
            raise ValueError(f"NUL sent to the database: {statement}")

    sa_event.listen(Engine, "before_cursor_execute", check)
    yield
    sa_event.remove(Engine, "before_cursor_execute", check)


@pytest.mark.anyio
@pytest.mark.parametrize("event_slug", ["%00", "testcon%00"])
@pytest.mark.parametrize(
    ("who", "expected"),
    [("admin", (404, {"detail": "Event not found."})), ("owner", (403, {"detail": NO_ACCESS}))],
    ids=["admin", "owner"],
)
async def test_a_nul_event_slug_is_never_sent_to_the_database(seed, refuse_nul, who, expected, event_slug):
    """Signed-in people get the answer for an unknown event, not a 500."""
    async with _client(seed.tokens[who]) as client:
        for room in (str(seed.room_id), "by-eventyay/42"):
            response = await _get(client, f"/workspace/events/by-slug/{event_slug}/rooms/{room}")
            assert (response.status_code, response.json()) == expected, room


@pytest.mark.anyio
async def test_internal_room_ids_keep_leading_zeros_meaningless_and_stay_in_range():
    assert internal_room_id("00000000007") == 7
    assert internal_room_id("0") == 0
    assert internal_room_id(str(2**31 - 1)) == 2**31 - 1
    for room_id in (str(2**31), "0" + str(2**31), "9" * 5000, "²", "-1", "1e3", ""):
        assert internal_room_id(room_id) is None, room_id
