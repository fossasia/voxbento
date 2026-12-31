"""Refusing admin/workspace deletion of live booths, rooms and events (#1600)."""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from fastapi_app import app
from portal import booth_publish, program_ingest
from portal.auth import create_user_token
from portal.booth_identity import make_booth_id, make_mediamtx_path, parse_booth_id
from portal.database import configure, create_booth, create_event, create_room, dispose, get_session, init_db
from portal.globals import booths
from portal.models import DBBooth, Event, EventMembership, Room, User
from portal.roles import EVENT_OWNER, INTERPRETER
from portal.routers.admin import LIVE_BOOTH_DELETE_ERROR

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("auto_csrf")]

ORIGIN = {"origin": "http://test"}


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    for booth_id in booths.booth_ids():
        await booths.remove_booth(*parse_booth_id(booth_id))
    await booths.take_changes()
    booth_publish._publishers.clear()
    booth_publish._tickets.clear()
    await dispose()


@pytest.fixture
async def world():
    async with get_session() as s:
        admin_user = User(email="admin@example.com", display_name="Admin", is_admin=True, email_verified=True)
        owner = User(email="owner@example.com", display_name="Owner", email_verified=True)
        s.add_all([admin_user, owner])
        await s.flush()

        main = await create_event(s, slug="main", display_name="Main Event")
        other = await create_event(s, slug="other", display_name="Other Event")
        hall = await create_room(s, event_id=main.id, display_name="Main Hall")
        idle_room = await create_room(s, event_id=main.id, display_name="Side Room")
        hi = await create_booth(s, event_id=main.id, room_id=hall.id, language_code="hi", language_name="Hindi")
        fr = await create_booth(s, event_id=main.id, room_id=idle_room.id, language_code="fr", language_name="French")

        s.add(EventMembership(user_id=owner.id, event_id=main.id, role=EVENT_OWNER))
        await s.flush()

        ids = {
            "main": main.id,
            "other": other.id,
            "hall": hall.id,
            "idle_room": idle_room.id,
            "hi": hi.id,
            "fr": fr.id,
        }

    admin_cookies = {"user_token": create_user_token(user_id=admin_user.id, email=admin_user.email, is_admin=True)}
    owner_cookies = {"user_token": create_user_token(user_id=owner.id, email=owner.email)}
    return {**ids, "admin_cookies": admin_cookies, "owner_cookies": owner_cookies}


async def _connect_booth(event_slug: str, room_id: int, language_code: str) -> str:
    booth_id = make_booth_id(event_slug, room_id, language_code)
    channel = make_mediamtx_path(event_slug, room_id, language_code)
    participant, _ = await booths.join_participant(
        booth_id, "Ana", INTERPRETER, language_code, channel, room_id=room_id, joined_by=f"sess-{language_code}"
    )
    await booths.set_broadcast_unlocked(booth_id, True, language_code, channel)
    await booths.update_participant_state(
        booth_id, participant.participant_id, language_code, channel, mic_active=True, ingest_connected=True
    )
    booth = booths.get_booth_sync(booth_id)
    assert booth is not None and booth.ingest_status == "connected"
    return booth_id


async def _record_disconnected_publisher(event_slug: str, room_id: int, language_code: str) -> tuple[str, str]:
    """Authorize a WHIP publish session while leaving ingest_status as 'disconnected'."""
    booth_id = make_booth_id(event_slug, room_id, language_code)
    channel = make_mediamtx_path(event_slug, room_id, language_code)
    participant, _ = await booths.join_participant(
        booth_id, "Ana", INTERPRETER, language_code, channel, room_id=room_id, joined_by=f"sess-pub-{language_code}"
    )
    await booths.set_broadcast_unlocked(booth_id, True, language_code, channel)
    ticket = booth_publish.issue_ticket(booth_id, participant.participant_id, channel)
    session_id = str(uuid4())
    assert await booth_publish.authorize_booth_publish(channel, ticket, session_id)
    booth = booths.get_booth_sync(booth_id)
    assert booth is not None and booth.ingest_status == "disconnected"
    return booth_id, session_id


class _FakeMediaMtxHttp:
    def __init__(self, status_code: int) -> None:
        self._status_code = status_code

    async def get(self, url: str, **_kwargs) -> httpx.Response:
        return httpx.Response(self._status_code, request=httpx.Request("GET", url))


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize(
    ("prefix", "use_detail_referer"),
    [
        ("/admin", False),
        ("/admin", True),
        ("/workspace", False),
        ("/workspace", True),
    ],
)
async def test_delete_live_booth_is_refused(world, prefix, use_detail_referer):
    booth_id = await _connect_booth("main", world["hall"], "hi")
    cookies = world["admin_cookies"] if prefix == "/admin" else world["owner_cookies"]
    list_path = f"{prefix}/events/{world['main']}/rooms/{world['hall']}/booths/"
    detail_path = f"{list_path}{world['hi']}/"
    headers = {**ORIGIN, **({"referer": f"http://test{detail_path}"} if use_detail_referer else {})}

    async with _client() as c:
        resp = await c.post(f"{detail_path}delete", cookies=cookies, headers=headers)

    expected_target = detail_path if use_detail_referer else list_path
    assert resp.status_code == 303
    assert resp.headers["location"] == f"{expected_target}?error={LIVE_BOOTH_DELETE_ERROR}"

    async with get_session() as s:
        row = (await s.execute(select(DBBooth).where(DBBooth.id == world["hi"]))).scalar_one_or_none()
        assert row is not None
    mem = booths.get_booth_sync(booth_id)
    assert mem is not None and mem.ingest_status == "connected" and mem.broadcast_unlocked


@pytest.mark.parametrize("use_detail_referer", [False, True])
async def test_delete_room_with_live_booth_is_refused(world, use_detail_referer):
    booth_id = await _connect_booth("main", world["hall"], "hi")
    list_path = f"/workspace/events/{world['main']}/rooms/"
    detail_path = f"{list_path}{world['hall']}/"
    headers = {**ORIGIN, **({"referer": f"http://test{detail_path}"} if use_detail_referer else {})}

    async with _client() as c:
        resp = await c.post(f"{detail_path}delete", cookies=world["owner_cookies"], headers=headers)

    expected_target = detail_path if use_detail_referer else list_path
    assert resp.status_code == 303
    assert resp.headers["location"] == f"{expected_target}?error={LIVE_BOOTH_DELETE_ERROR}"

    async with get_session() as s:
        room = (await s.execute(select(Room).where(Room.id == world["hall"]))).scalar_one_or_none()
        booth = (await s.execute(select(DBBooth).where(DBBooth.id == world["hi"]))).scalar_one_or_none()
        assert room is not None and booth is not None
    mem = booths.get_booth_sync(booth_id)
    assert mem is not None and mem.ingest_status == "connected"


@pytest.mark.parametrize("use_detail_referer", [False, True])
async def test_delete_event_with_live_booth_is_refused(world, use_detail_referer):
    booth_id = await _connect_booth("main", world["hall"], "hi")
    list_path = "/admin/events/"
    detail_path = f"/admin/events/{world['main']}/"
    headers = {**ORIGIN, **({"referer": f"http://test{detail_path}"} if use_detail_referer else {})}

    async with _client() as c:
        resp = await c.post(f"{detail_path}delete", cookies=world["admin_cookies"], headers=headers)

    expected_target = detail_path if use_detail_referer else list_path
    assert resp.status_code == 303
    assert resp.headers["location"] == f"{expected_target}?error={LIVE_BOOTH_DELETE_ERROR}"

    async with get_session() as s:
        ev = (await s.execute(select(Event).where(Event.id == world["main"]))).scalar_one_or_none()
        assert ev is not None
    mem = booths.get_booth_sync(booth_id)
    assert mem is not None and mem.ingest_status == "connected"


async def test_foreign_event_live_booth_in_room_blocks_room_delete(world):
    """A booth belonging to another event placed in this room and currently live must block room delete."""
    async with get_session() as s:
        foreign_booth = await create_booth(
            s, event_id=world["other"], room_id=world["idle_room"], language_code="de", language_name="German"
        )
        foreign_booth_id = foreign_booth.id

    mem_id = await _connect_booth("other", world["idle_room"], "de")

    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{world['main']}/rooms/{world['idle_room']}/delete",
            cookies=world["admin_cookies"],
            headers=ORIGIN,
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/admin/events/{world['main']}/rooms/?error={LIVE_BOOTH_DELETE_ERROR}"

    async with get_session() as s:
        room = (await s.execute(select(Room).where(Room.id == world["idle_room"]))).scalar_one_or_none()
        fb = (await s.execute(select(DBBooth).where(DBBooth.id == foreign_booth_id))).scalar_one_or_none()
        assert room is not None and fb is not None
    mem = booths.get_booth_sync(mem_id)
    assert mem is not None and mem.ingest_status == "connected"


async def test_idle_booth_room_and_event_still_delete(world):
    async with _client() as c:
        r_booth = await c.post(
            f"/admin/events/{world['main']}/rooms/{world['idle_room']}/booths/{world['fr']}/delete",
            cookies=world["admin_cookies"],
            headers=ORIGIN,
        )
        assert r_booth.status_code == 303
        assert "error=" not in r_booth.headers["location"]

        r_room = await c.post(
            f"/admin/events/{world['main']}/rooms/{world['idle_room']}/delete",
            cookies=world["admin_cookies"],
            headers=ORIGIN,
        )
        assert r_room.status_code == 303
        assert "error=" not in r_room.headers["location"]

        r_event = await c.post(
            f"/admin/events/{world['main']}/delete",
            cookies=world["admin_cookies"],
            headers=ORIGIN,
        )
        assert r_event.status_code == 303
        assert "error=" not in r_event.headers["location"]

    async with get_session() as s:
        assert (await s.execute(select(DBBooth).where(DBBooth.id == world["fr"]))).scalar_one_or_none() is None
        assert (await s.execute(select(Room).where(Room.id == world["idle_room"]))).scalar_one_or_none() is None
        assert (await s.execute(select(Event).where(Event.id == world["main"]))).scalar_one_or_none() is None


async def test_delete_live_booth_malformed_referer_falls_back_to_list(world):
    booth_id = await _connect_booth("main", world["hall"], "hi")
    list_path = f"/admin/events/{world['main']}/rooms/{world['hall']}/booths/"
    detail_path = f"{list_path}{world['hi']}/"

    async with _client() as c:
        resp = await c.post(
            f"{detail_path}delete",
            cookies=world["admin_cookies"],
            headers={**ORIGIN, "referer": "http://["},
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == f"{list_path}?error={LIVE_BOOTH_DELETE_ERROR}"
    async with get_session() as s:
        row = (await s.execute(select(DBBooth).where(DBBooth.id == world["hi"]))).scalar_one_or_none()
        assert row is not None
    mem = booths.get_booth_sync(booth_id)
    assert mem is not None and mem.ingest_status == "connected"


@pytest.mark.parametrize("target", ["booth", "room", "event"])
async def test_recorded_publisher_with_disconnected_ingest_blocks_delete(world, monkeypatch, target):
    """A booth actively publishing over WHIP must block booth/room/event delete even while ingest_status is disconnected."""
    booth_id, _ = await _record_disconnected_publisher("main", world["hall"], "hi")
    monkeypatch.setattr(booth_publish, "get_http_client", lambda: _FakeMediaMtxHttp(200))

    if target == "booth":
        delete_url = f"/admin/events/{world['main']}/rooms/{world['hall']}/booths/{world['hi']}/delete"
        expected_loc = f"/admin/events/{world['main']}/rooms/{world['hall']}/booths/?error={LIVE_BOOTH_DELETE_ERROR}"
    elif target == "room":
        delete_url = f"/admin/events/{world['main']}/rooms/{world['hall']}/delete"
        expected_loc = f"/admin/events/{world['main']}/rooms/?error={LIVE_BOOTH_DELETE_ERROR}"
    else:
        delete_url = f"/admin/events/{world['main']}/delete"
        expected_loc = f"/admin/events/?error={LIVE_BOOTH_DELETE_ERROR}"

    async with _client() as c:
        resp = await c.post(delete_url, cookies=world["admin_cookies"], headers=ORIGIN)

    assert resp.status_code == 303
    assert resp.headers["location"] == expected_loc
    async with get_session() as s:
        assert (await s.execute(select(Event).where(Event.id == world["main"]))).scalar_one_or_none() is not None
        assert (await s.execute(select(Room).where(Room.id == world["hall"]))).scalar_one_or_none() is not None
        assert (await s.execute(select(DBBooth).where(DBBooth.id == world["hi"]))).scalar_one_or_none() is not None
    assert booth_id in booth_publish._publishers


async def test_stale_recorded_publisher_does_not_block_delete(world, monkeypatch):
    """When MediaMTX confirms the recorded session is gone and the path has no source, deletion proceeds."""
    booth_id, _ = await _record_disconnected_publisher("main", world["hall"], "hi")
    monkeypatch.setattr(booth_publish, "get_http_client", lambda: _FakeMediaMtxHttp(404))

    async def _no_media_path(_path: str):
        return None

    monkeypatch.setattr(program_ingest, "media_path", _no_media_path)

    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{world['main']}/rooms/{world['hall']}/booths/{world['hi']}/delete",
            cookies=world["admin_cookies"],
            headers=ORIGIN,
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/admin/events/{world['main']}/rooms/{world['hall']}/booths/"
    async with get_session() as s:
        assert (await s.execute(select(DBBooth).where(DBBooth.id == world["hi"]))).scalar_one_or_none() is None
    assert booth_id not in booth_publish._publishers


async def test_error_banner_renders_on_delete_pages(world):
    pages = [
        f"/admin/events/?error={LIVE_BOOTH_DELETE_ERROR}",
        f"/admin/events/{world['main']}/?error={LIVE_BOOTH_DELETE_ERROR}",
        f"/admin/events/{world['main']}/rooms/?error={LIVE_BOOTH_DELETE_ERROR}",
        f"/admin/events/{world['main']}/rooms/{world['hall']}/?error={LIVE_BOOTH_DELETE_ERROR}",
        f"/admin/events/{world['main']}/rooms/{world['hall']}/booths/?error={LIVE_BOOTH_DELETE_ERROR}",
        f"/admin/events/{world['main']}/rooms/{world['hall']}/booths/{world['hi']}/?error={LIVE_BOOTH_DELETE_ERROR}",
    ]
    async with _client() as c:
        for path in pages:
            resp = await c.get(path, cookies=world["admin_cookies"])
            assert resp.status_code == 200, path
            assert "cannot be deleted while a broadcast is live" in resp.text, path
            assert "Mission Control" in resp.text, path
