"""Deleting a booth, room or event ends what the booth runs in memory, not only its rows (#1310)."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi_app import app
from portal import booth_publish
from portal import globals as portal_globals
from portal.auth import create_user_token
from portal.booth_identity import make_booth_id, make_mediamtx_path, parse_booth_id
from portal.booth_publish import PublishTicket, still_entitled
from portal.database import configure, create_booth, create_event, create_room, dispose, get_session, init_db
from portal.globals import booths
from portal.models import DBBooth, DeveloperAccount, Event, EventMembership, OAuthClient, OAuthToken, Room, User
from portal.roles import EVENT_OWNER, INTERPRETER
from portal.routers import admin, api_v1
from portal.routers.oauth import hash_token
from portal.transcription.providers.base import ProviderConfig
from portal.transcription.worker import TranscriptionWorkerSession, active_workers
from portal.websockets import revocation
from portal.websockets.manager import Session, manager

# These tests are not about CSRF; their requests carry the token a real page would send.
pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("auto_csrf")]

ORIGIN = {"origin": "http://test"}
ACCESS_TOKEN = "booth-delete-cleanup-token"
API_HEADERS = {"Authorization": f"Bearer {ACCESS_TOKEN}"}


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    for booth_id in booths.booth_ids():
        await booths.remove_booth(*parse_booth_id(booth_id))
    await booths.take_changes()
    active_workers.clear()
    await dispose()


@pytest.fixture
async def site():
    """Two events. ``main`` has rooms ``hall`` (es, fr, nl) and ``side`` (de); ``other`` has one room (it).

    Every booth is live except ``nl``, which nobody has opened.
    """
    async with get_session() as s:
        owner = User(email="owner@example.com", display_name="Owner", is_admin=True, email_verified=True)
        event_owner = User(email="event-owner@example.com", display_name="Event owner", email_verified=True)
        s.add_all([owner, event_owner])
        await s.flush()
        main = await create_event(s, slug="main", display_name="Main")
        other = await create_event(s, slug="other", display_name="Other")
        hall = await create_room(s, event_id=main.id, display_name="Hall")
        hall.eventyay_room_id = "hall"
        side = await create_room(s, event_id=main.id, display_name="Side")
        elsewhere = await create_room(s, event_id=other.id, display_name="Elsewhere")
        es = await create_booth(s, event_id=main.id, room_id=hall.id, language_code="es", language_name="Spanish")
        await create_booth(s, event_id=main.id, room_id=hall.id, language_code="fr", language_name="French")
        await create_booth(s, event_id=main.id, room_id=hall.id, language_code="nl", language_name="Dutch")
        await create_booth(s, event_id=main.id, room_id=side.id, language_code="de", language_name="German")
        await create_booth(s, event_id=other.id, room_id=elsewhere.id, language_code="it", language_name="Italian")
        account = DeveloperAccount(user_id=owner.id, status="approved")
        s.add_all(
            [
                account,
                EventMembership(user_id=owner.id, event_id=main.id, role=EVENT_OWNER),
                EventMembership(user_id=event_owner.id, event_id=main.id, role=EVENT_OWNER),
            ]
        )
        await s.flush()
        client = OAuthClient(developer_account_id=account.id, client_id="cleanup-client", name="Cleanup app")
        s.add(client)
        await s.flush()
        s.add(
            OAuthToken(
                client_id=client.id,
                user_id=owner.id,
                event_id=main.id,
                scopes=["events:write", "rooms:write", "booths:write"],
                access_token_hash=hash_token(ACCESS_TOKEN),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        ids = {
            "main": main.id,
            "other": other.id,
            "hall": hall.id,
            "side": side.id,
            "elsewhere": elsewhere.id,
            "es": es.id,
        }
    cookies = {"user_token": create_user_token(user_id=owner.id, email=owner.email, is_admin=True)}
    owner_cookies = {"user_token": create_user_token(user_id=event_owner.id, email=event_owner.email)}
    booth_ids = {
        "es": await _make_live("main", ids["hall"], "es"),
        "fr": await _make_live("main", ids["hall"], "fr"),
        "de": await _make_live("main", ids["side"], "de"),
        "it": await _make_live("other", ids["elsewhere"], "it"),
    }
    await booths.take_changes()  # saved for recovery, as the portal's saver would have done
    booth_ids["nl"] = make_booth_id("main", ids["hall"], "nl")
    return {**ids, "cookies": cookies, "owner_cookies": owner_cookies, "booth_ids": booth_ids}


async def _noop(*_args, **_kwargs) -> None:
    return None


async def _make_live(event_slug: str, room_id: int, code: str) -> str:
    """A booth on air: an interpreter, Go Live on, a chat message and a captions worker."""
    booth_id = make_booth_id(event_slug, room_id, code)
    channel = make_mediamtx_path(event_slug, room_id, code)
    participant, _ = await booths.join_participant(
        booth_id, "Ana", INTERPRETER, code, channel, room_id=room_id, joined_by=f"session-{code}"
    )
    await booths.set_broadcast_unlocked(booth_id, True, code, channel)
    await booths.add_chat_message(booth_id, participant.participant_id, "note from the old team", code, channel)
    active_workers[booth_id] = TranscriptionWorkerSession(
        event_slug, code, booth_id, _noop, "local", "tiny", ProviderConfig(api_key=None), room_id=room_id
    )
    return booth_id


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _assert_ended(booth_id: str, changes: dict) -> None:
    assert booths.get_booth_sync(booth_id) is None
    assert booth_id not in active_workers
    # None tells the recovery saver to delete the booth's live-state row.
    assert changes[booth_id] is None


def _assert_running(booth_id: str, changes: dict) -> None:
    booth = booths.get_booth_sync(booth_id)
    assert booth is not None and booth.broadcast_unlocked and booth.chat_messages
    assert booth_id in active_workers
    assert booth_id not in changes


def _assert_kept_after_a_failed_delete(booth_id: str, changes: dict) -> None:
    # The revoke before the commit already closed its sessions and stopped its broadcast,
    # but the booth keeps its state and captions since the delete never happened.
    booth = booths.get_booth_sync(booth_id)
    assert booth is not None and not booth.broadcast_unlocked and booth.chat_messages
    assert booth_id in active_workers
    assert changes[booth_id] is not None


async def test_deleting_a_booth_ends_only_that_booth(site):
    ids = site["booth_ids"]
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{site['main']}/rooms/{site['hall']}/booths/{site['es']}/delete",
            headers=ORIGIN,
            cookies=site["cookies"],
            follow_redirects=False,
        )
    assert resp.status_code == 303
    changes = await booths.take_changes()
    await _assert_ended(ids["es"], changes)
    for code in ("fr", "de", "it"):
        _assert_running(ids[code], changes)


async def test_an_event_owner_deleting_from_the_workspace_ends_the_booth(site):
    ids = site["booth_ids"]
    async with _client() as c:
        resp = await c.post(
            f"/workspace/events/{site['main']}/rooms/{site['hall']}/booths/{site['es']}/delete",
            headers=ORIGIN,
            cookies=site["owner_cookies"],
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/workspace/")
    changes = await booths.take_changes()
    await _assert_ended(ids["es"], changes)
    _assert_running(ids["fr"], changes)


async def test_deleting_a_room_ends_its_booths(site):
    ids = site["booth_ids"]
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{site['main']}/rooms/{site['hall']}/delete",
            headers=ORIGIN,
            cookies=site["cookies"],
            follow_redirects=False,
        )
    assert resp.status_code == 303
    changes = await booths.take_changes()
    for code in ("es", "fr", "nl"):  # nl was never opened: nothing to end, and nothing is created
        await _assert_ended(ids[code], changes)
    for code in ("de", "it"):
        _assert_running(ids[code], changes)


async def test_deleting_an_event_ends_its_booths(site):
    ids = site["booth_ids"]
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{site['main']}/delete", headers=ORIGIN, cookies=site["cookies"], follow_redirects=False
        )
    assert resp.status_code == 303
    changes = await booths.take_changes()
    for code in ("es", "fr", "de"):
        await _assert_ended(ids[code], changes)
    _assert_running(ids["it"], changes)


async def test_deleting_an_event_ends_another_events_booth_in_its_rooms(site):
    """Deleting the event deletes its rooms, so a booth of another event placed in one goes too."""
    async with get_session() as s:
        stray_row = await create_booth(
            s, event_id=site["other"], room_id=site["side"], language_code="pt", language_name="Portuguese"
        )
        stray_row_id = stray_row.id
    stray = await _make_live("other", site["side"], "pt")
    await booths.take_changes()
    async with _client() as c:
        await c.post(f"/admin/events/{site['main']}/delete", headers=ORIGIN, cookies=site["cookies"])
    async with get_session() as s:
        assert await s.get(DBBooth, stray_row_id) is None
    changes = await booths.take_changes()
    await _assert_ended(stray, changes)
    _assert_running(site["booth_ids"]["it"], changes)


async def test_booths_keep_running_until_the_event_delete_succeeds(site, monkeypatch):
    """A rolled-back delete leaves the event in place, so its booths must keep running."""
    ids = site["booth_ids"]
    real_delete = admin.delete_event
    attempts = []

    async def locked_once(session, event_id):
        attempts.append(event_id)
        if len(attempts) == 1:
            raise SQLAlchemyError("database is locked")
        return await real_delete(session, event_id)

    monkeypatch.setattr(admin, "delete_event", locked_once)
    async with _client() as c:
        failed = await c.post(
            f"/admin/events/{site['main']}/delete", headers=ORIGIN, cookies=site["cookies"], follow_redirects=False
        )
        assert failed.headers["location"].endswith("events/?error=delete_failed")
        changes = await booths.take_changes()
        for code in ("es", "fr", "de"):
            _assert_kept_after_a_failed_delete(ids[code], changes)
        _assert_running(ids["it"], changes)

        retried = await c.post(
            f"/admin/events/{site['main']}/delete", headers=ORIGIN, cookies=site["cookies"], follow_redirects=False
        )
    assert retried.headers["location"].endswith("/events/")
    async with get_session() as session:
        assert await session.get(Event, site["main"]) is None
    changes = await booths.take_changes()
    for code in ("es", "fr", "de"):
        await _assert_ended(ids[code], changes)
    _assert_running(ids["it"], changes)


async def test_a_booth_added_back_after_a_delete_starts_off_air(site):
    async with _client() as c:
        await c.post(
            f"/admin/events/{site['main']}/rooms/{site['hall']}/booths/{site['es']}/delete",
            headers=ORIGIN,
            cookies=site["cookies"],
        )
        await c.post(
            f"/admin/events/{site['main']}/rooms/{site['hall']}/booths/",
            data={"language_code": "es", "language_name": "Spanish"},
            headers=ORIGIN,
            cookies=site["cookies"],
        )
        state = await c.get(f"/api/events/main/booths/es/state?room_id={site['hall']}", cookies=site["cookies"])
    assert state.status_code == 200
    assert state.json()["broadcast_unlocked"] is False
    assert state.json()["chat_messages"] == []


async def test_room_setup_ends_the_booths_it_removes(site):
    """The guided setup deletes booths no longer wanted; one publishing right now is kept."""
    ids = site["booth_ids"]
    fr = booths.get_booth_sync(ids["fr"])
    channel = make_mediamtx_path("main", site["hall"], "fr")
    await booths.update_participant_state(ids["fr"], fr.active_interpreter_id, "fr", channel, ingest_connected=True)
    await booths.take_changes()
    data = {"display_name": "Hall", "spoken_language": "en", "languages": ["nl"], "delivery_nl": "interpreter"}
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{site['main']}/rooms/{site['hall']}/setup",
            data=data,
            headers=ORIGIN,
            cookies=site["cookies"],
            follow_redirects=False,
        )
    assert resp.status_code == 303 and "kept_live=fr" in resp.headers["location"]
    changes = await booths.take_changes()
    await _assert_ended(ids["es"], changes)
    assert booths.get_booth_sync(ids["fr"]).ingest_status == "connected"
    assert ids["fr"] in active_workers


async def test_api_v1_booth_delete_ends_the_booth(site):
    ids = site["booth_ids"]
    async with _client() as c:
        resp = await c.delete("/api/v1/events/main/rooms/hall/booths/es", headers=API_HEADERS)
    assert resp.status_code == 200
    changes = await booths.take_changes()
    await _assert_ended(ids["es"], changes)
    _assert_running(ids["fr"], changes)


async def test_api_v1_booth_delete_is_refused_while_the_booth_is_live(site):
    booth_id = site["booth_ids"]["es"]
    es = booths.get_booth_sync(booth_id)
    channel = make_mediamtx_path("main", site["hall"], "es")
    await booths.update_participant_state(booth_id, es.active_interpreter_id, "es", channel, ingest_connected=True)
    await booths.take_changes()
    async with _client() as c:
        resp = await c.delete("/api/v1/events/main/rooms/hall/booths/es", headers=API_HEADERS)
    assert resp.status_code == 409
    _assert_running(booth_id, await booths.take_changes())
    async with get_session() as s:
        assert await s.get(DBBooth, site["es"]) is not None


@pytest.mark.parametrize("case", ["publishing", "ended", "retry", "older_live", "unavailable", "path_source"])
async def test_api_v1_booth_delete_checks_whip_before_browser_reports_ingest(site, monkeypatch, case):
    booth_id = site["booth_ids"]["es"]
    channel = make_mediamtx_path("main", site["hall"], "es")
    booth = booths.get_booth_sync(booth_id)
    monkeypatch.setattr(booth_publish, "_publishers", {})

    async def publish():
        ticket = booth_publish.issue_ticket(booth_id, booth.active_interpreter_id, channel)
        session_id = str(uuid4())
        assert await booth_publish.authorize_booth_publish(channel, ticket, session_id)
        return session_id

    original = await publish()
    failed_retry = await publish() if case == "older_live" else None
    assert booth.ingest_status == "disconnected"
    kicks = []

    async def control(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            kicks.append(request.url.path)
            return httpx.Response(200)
        if failed_retry and request.url.path == f"/v3/webrtcsessions/get/{failed_retry}":
            return httpx.Response(404)
        if request.url.path == f"/v3/webrtcsessions/get/{original}":
            if case in ("publishing", "older_live"):
                return httpx.Response(200, json={"id": original})
            if case == "unavailable":
                raise httpx.ReadTimeout("MediaMTX unavailable")
            if case == "retry":
                await publish()  # A new publisher arrives while the stale session is being checked.
            return httpx.Response(404)
        assert request.url.path == f"/v3/paths/get/{channel}"
        if case == "path_source":
            return httpx.Response(200, json={"name": channel, "source": {"type": "webRTCSession", "id": str(uuid4())}})
        return httpx.Response(404)

    async with AsyncClient(transport=httpx.MockTransport(control)) as media, _client() as c:
        monkeypatch.setattr(portal_globals, "shared_http_client", media)
        response = await c.delete("/api/v1/events/main/rooms/hall/booths/es", headers=API_HEADERS)

    assert not kicks
    if case == "ended":
        assert response.status_code == 200
        assert not booth_publish.take_booth_publishers(booth_id)
        await _assert_ended(booth_id, await booths.take_changes())
    else:
        assert response.status_code == 409
        _assert_running(booth_id, await booths.take_changes())
        records = booth_publish.take_booth_publishers(booth_id)
        recorded = {record.session_id for record in records}
        if case == "retry":
            assert recorded - {original}
        else:
            assert original in recorded
        async with get_session() as s:
            assert await s.get(DBBooth, site["es"]) is not None


async def test_api_v1_booth_delete_blocks_publish_from_before_revocation_through_commit(site, monkeypatch):
    booth_id = site["booth_ids"]["es"]
    channel = make_mediamtx_path("main", site["hall"], "es")
    participant_id = booths.get_booth_sync(booth_id).active_interpreter_id
    ticket = PublishTicket(booth_id, participant_id, channel, float("inf"))
    assert still_entitled(ticket)
    revoke = api_v1.revoke_booths_for_deleted_entity
    commit = AsyncSession.commit
    stages = []

    async def try_to_publish(stage):
        stages.append(stage)
        assert not still_entitled(ticket)
        with pytest.raises(PermissionError):
            await booths.set_broadcast_unlocked(booth_id, True, "es", channel)
        with pytest.raises(PermissionError):
            await booths.update_participant_state(booth_id, participant_id, "es", channel, ingest_connected=True)

    async def before_revoke(*args, **kwargs):
        await try_to_publish("revoke")
        await revoke(*args, **kwargs)

    async def before_commit(session):
        await try_to_publish("commit")
        await commit(session)

    monkeypatch.setattr(api_v1, "revoke_booths_for_deleted_entity", before_revoke)
    monkeypatch.setattr(AsyncSession, "commit", before_commit)
    async with _client() as c:
        resp = await c.delete("/api/v1/events/main/rooms/hall/booths/es", headers=API_HEADERS)
    assert resp.status_code == 200
    assert stages[:2] == ["revoke", "commit"]
    await _assert_ended(booth_id, await booths.take_changes())


async def test_api_v1_failed_booth_delete_keeps_state_and_releases_publish_guard(site, monkeypatch):
    booth_id = site["booth_ids"]["es"]
    channel = make_mediamtx_path("main", site["hall"], "es")
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "commit", AsyncMock(side_effect=SQLAlchemyError("commit failed")))
            resp = await c.delete("/api/v1/events/main/rooms/hall/booths/es", headers=API_HEADERS)
    assert resp.status_code == 500
    _assert_kept_after_a_failed_delete(booth_id, await booths.take_changes())
    async with get_session() as s:
        assert await s.get(DBBooth, site["es"]) is not None
    await booths.set_broadcast_unlocked(booth_id, True, "es", channel)
    participant_id = booths.get_booth_sync(booth_id).active_interpreter_id
    await booths.update_participant_state(booth_id, participant_id, "es", channel, ingest_connected=True)
    assert booths.get_booth_sync(booth_id).ingest_status == "connected"


async def test_api_v1_room_delete_stops_its_captions(site):
    ids = site["booth_ids"]
    async with _client() as c:
        resp = await c.delete("/api/v1/events/main/rooms/hall", headers=API_HEADERS)
    assert resp.status_code == 204
    changes = await booths.take_changes()
    for code in ("es", "fr"):
        await _assert_ended(ids[code], changes)
    _assert_running(ids["de"], changes)


async def test_api_v1_event_delete_stops_its_captions(site):
    ids = site["booth_ids"]
    async with _client() as c:
        resp = await c.delete("/api/v1/events/main", headers=API_HEADERS)
    assert resp.status_code == 204
    changes = await booths.take_changes()
    for code in ("es", "fr", "de"):
        await _assert_ended(ids[code], changes)
    _assert_running(ids["it"], changes)
    async with get_session() as s:
        assert await s.get(Room, site["hall"]) is not None  # soft delete: the rows stay


async def test_api_v1_event_delete_stops_a_worker_whose_booth_is_not_in_memory(site):
    """The legacy transcription start runs a worker from the booth row without adding the booth to memory."""
    nl = site["booth_ids"]["nl"]
    active_workers[nl] = TranscriptionWorkerSession(
        "main", "nl", nl, _noop, "local", "tiny", ProviderConfig(api_key=None), room_id=site["hall"]
    )
    async with _client() as c:
        resp = await c.delete("/api/v1/events/main", headers=API_HEADERS)
    assert resp.status_code == 204
    assert nl not in active_workers


async def test_api_v1_room_delete_that_fails_leaves_its_booths_running(site, monkeypatch):
    ids = site["booth_ids"]

    async def locked(*_args, **_kwargs):
        raise SQLAlchemyError("database is locked")

    monkeypatch.setattr(api_v1, "delete_db_room", locked)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.delete("/api/v1/events/main/rooms/hall", headers=API_HEADERS)
    assert resp.status_code == 500
    changes = await booths.take_changes()
    for code in ("es", "fr"):
        _assert_kept_after_a_failed_delete(ids[code], changes)


async def test_a_booth_still_leaves_memory_when_stopping_its_captions_fails(site, monkeypatch):
    ids = site["booth_ids"]
    monkeypatch.setattr(revocation, "stop_transcription_worker", AsyncMock(side_effect=RuntimeError("stop failed")))
    with pytest.raises(RuntimeError):
        await revocation.end_deleted_booths([("main", site["hall"], "es")])
    assert booths.get_booth_sync(ids["es"]) is None


async def _place_stray_booth(site) -> tuple[str, int]:
    """A live booth of the ``other`` event placed in the ``hall`` room of ``main``."""
    async with get_session() as s:
        row = await create_booth(
            s, event_id=site["other"], room_id=site["hall"], language_code="pt", language_name="Portuguese"
        )
        row_id = row.id
    stray = await _make_live("other", site["hall"], "pt")
    await booths.take_changes()
    return stray, row_id


async def test_api_v1_room_delete_ends_another_events_booth_in_the_room(site):
    stray, row_id = await _place_stray_booth(site)
    async with _client() as c:
        resp = await c.delete("/api/v1/events/main/rooms/hall", headers=API_HEADERS)
    assert resp.status_code == 204
    async with get_session() as s:
        assert await s.get(DBBooth, row_id) is None
    changes = await booths.take_changes()
    await _assert_ended(stray, changes)
    _assert_running(site["booth_ids"]["it"], changes)


async def test_api_v1_room_update_ends_the_booths_of_dropped_languages(site):
    ids = site["booth_ids"]
    async with _client() as c:
        resp = await c.put("/api/v1/events/main/rooms/hall", json={"target_languages": ["fr"]}, headers=API_HEADERS)
    assert resp.status_code == 200, resp.text
    assert [b["language"] for b in resp.json()["booths"]] == ["fr"]
    changes = await booths.take_changes()
    for code in ("es", "nl"):
        await _assert_ended(ids[code], changes)
    for code in ("fr", "de", "it"):
        _assert_running(ids[code], changes)


async def test_api_v1_room_update_closes_the_sockets_of_dropped_languages(site, monkeypatch):
    closed = []

    async def close(booth_id):
        closed.append(booth_id)

    monkeypatch.setattr(revocation.manager, "close_booth_sessions", close)
    async with _client() as c:
        resp = await c.put("/api/v1/events/main/rooms/hall", json={"target_languages": ["fr"]}, headers=API_HEADERS)
    assert resp.status_code == 200, resp.text
    ids = site["booth_ids"]
    assert sorted(closed) == sorted([ids["es"], ids["nl"]])


async def test_api_v1_room_update_that_fails_to_commit_keeps_the_dropped_booths_connected(site, monkeypatch):
    closed = []

    async def close(booth_id):
        closed.append(booth_id)

    async def locked(_self):
        raise SQLAlchemyError("database is locked")

    monkeypatch.setattr(revocation.manager, "close_booth_sessions", close)
    monkeypatch.setattr(AsyncSession, "commit", locked)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.put("/api/v1/events/main/rooms/hall", json={"target_languages": ["fr"]}, headers=API_HEADERS)
    assert resp.status_code == 500
    assert closed == []
    assert site["booth_ids"]["es"] in active_workers
    monkeypatch.undo()
    async with get_session() as s:
        codes = (await s.execute(select(DBBooth.language_code).where(DBBooth.room_id == site["hall"]))).scalars()
        assert sorted(codes) == ["es", "fr", "nl"]


async def test_api_v1_room_update_refused_for_one_language_leaves_every_booth_running(site):
    """es comes before fr, so a check made booth by booth would end es before refusing fr."""
    ids = site["booth_ids"]
    fr = booths.get_booth_sync(ids["fr"])
    channel = make_mediamtx_path("main", site["hall"], "fr")
    await booths.update_participant_state(ids["fr"], fr.active_interpreter_id, "fr", channel, ingest_connected=True)
    await booths.take_changes()
    async with _client() as c:
        resp = await c.put("/api/v1/events/main/rooms/hall", json={"target_languages": ["nl"]}, headers=API_HEADERS)
    assert resp.status_code == 409
    changes = await booths.take_changes()
    _assert_running(ids["es"], changes)
    assert ids["fr"] in active_workers


async def test_api_v1_room_update_stops_captions_only_after_the_commit(site, monkeypatch):
    order = []
    real_commit = AsyncSession.commit

    async def commit(self):
        order.append("commit")
        await real_commit(self)

    async def stop(_booth_id):
        order.append("stop")

    monkeypatch.setattr(AsyncSession, "commit", commit)
    monkeypatch.setattr(revocation, "stop_transcription_worker", stop)
    async with _client() as c:
        resp = await c.put("/api/v1/events/main/rooms/hall", json={"target_languages": ["fr"]}, headers=API_HEADERS)
    assert resp.status_code == 200
    assert "stop" in order and order.index("commit") < order.index("stop")


async def test_api_v1_room_update_ends_a_booth_brought_back_before_the_commit(site, monkeypatch):
    """A join landing before the update commits brings the dropped booth back in memory."""
    ids = site["booth_ids"]
    real_commit = AsyncSession.commit

    async def commit(self):
        channel = make_mediamtx_path("main", site["hall"], "es")
        await booths.join_participant(
            ids["es"], "Ben", INTERPRETER, "es", channel, room_id=site["hall"], joined_by="session-late"
        )
        await real_commit(self)

    monkeypatch.setattr(AsyncSession, "commit", commit)
    async with _client() as c:
        resp = await c.put("/api/v1/events/main/rooms/hall", json={"target_languages": ["fr"]}, headers=API_HEADERS)
    assert resp.status_code == 200, resp.text
    assert booths.get_booth_sync(ids["es"]) is None


@pytest.mark.parametrize(
    "path", ["/api/v1/events/main/rooms/hall/booths/es", "/api/v1/events/main/rooms/hall", "/api/v1/events/main"]
)
async def test_api_v1_delete_ends_the_booth_only_after_the_commit(site, monkeypatch, path):
    """A delete that fails to commit is rolled back, so its booths must still be running then."""
    order = []
    real_commit = AsyncSession.commit

    async def commit(self):
        order.append("commit")
        await real_commit(self)

    async def stop(_booth_id):
        order.append("stop")

    monkeypatch.setattr(AsyncSession, "commit", commit)
    monkeypatch.setattr(revocation, "stop_transcription_worker", stop)
    async with _client() as c:
        resp = await c.delete(path, headers=API_HEADERS)
    assert resp.status_code in (200, 204)
    assert "stop" in order and order.index("commit") < order.index("stop")


async def test_a_booth_added_back_while_the_old_worker_stops_keeps_its_state(site, monkeypatch):
    """Stopping a worker waits for it to finish; a booth added back and joined meanwhile is the new one."""
    booth_id = site["booth_ids"]["es"]
    channel = make_mediamtx_path("main", site["hall"], "es")

    async def slow_stop(_booth_id):
        await booths.join_participant(
            booth_id, "Bea", INTERPRETER, "es", channel, room_id=site["hall"], joined_by="session-new"
        )

    monkeypatch.setattr(revocation, "stop_transcription_worker", slow_stop)
    await revocation.end_deleted_booths([("main", site["hall"], "es")])
    booth = booths.get_booth_sync(booth_id)
    assert booth is not None and not booth.chat_messages


@pytest.mark.parametrize("path", ["/api/v1/events/main/rooms/hall", "/api/v1/events/main"])
async def test_api_v1_delete_clears_every_booth_before_a_stop_is_cut_short(site, monkeypatch, path):
    """A stop cut short by shutdown must not leave the other booths' live state saved for the next start."""
    ids = site["booth_ids"]

    async def cut_short(_booth_id):
        raise asyncio.CancelledError

    monkeypatch.setattr(revocation, "stop_transcription_worker", cut_short)
    # The middleware turns the cancel into its own error; only what is left in memory matters here.
    with contextlib.suppress(BaseException):
        async with _client() as c:
            await c.delete(path, headers=API_HEADERS)
    for code in ("es", "fr"):
        assert booths.get_booth_sync(ids[code]) is None


async def test_admin_delete_clears_every_booth_before_a_stop_is_cut_short(site, monkeypatch):
    ids = site["booth_ids"]
    monkeypatch.setattr(revocation, "stop_transcription_worker", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await revocation.end_deleted_booths([("main", site["hall"], "es"), ("main", site["hall"], "fr")])
    for code in ("es", "fr"):
        assert booths.get_booth_sync(ids[code]) is None


class _Socket:
    """A booth socket still open in the portal: it can send ``booth:join`` until it is revoked."""

    def __init__(self) -> None:
        self.closed = False

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True


@pytest.fixture
def open_socket():
    opened: list[_Socket] = []

    def open_(booth_id: str) -> tuple[_Socket, Session]:
        ws = _Socket()
        session = Session(
            booth_id=booth_id,
            participant_id=None,
            language=None,
            channel_id=f"{booth_id}-audio",
            granted_role=INTERPRETER,
        )
        manager.add(ws, session)
        opened.append(ws)
        return ws, session

    yield open_
    for ws in opened:
        manager.remove(ws)


async def test_api_v1_room_update_closes_a_dropped_booth_before_clearing_it(site, monkeypatch, open_socket):
    """A join from a socket that is not closed yet would bring the cleared booth back in memory."""
    booth_id = site["booth_ids"]["es"]
    channel = make_mediamtx_path("main", site["hall"], "es")
    _, session = open_socket(booth_id)
    real_remove = booths.remove_booth

    async def remove_then_join(event_slug, room_id, code):
        await real_remove(event_slug, room_id, code)
        # The handler drops every message a revoked session sends.
        if not session.revoked:
            await booths.join_participant(
                booth_id, "Ben", INTERPRETER, "es", channel, room_id=site["hall"], joined_by="session-open"
            )

    monkeypatch.setattr(booths, "remove_booth", remove_then_join)
    async with _client() as c:
        resp = await c.put("/api/v1/events/main/rooms/hall", json={"target_languages": ["fr"]}, headers=API_HEADERS)
    assert resp.status_code == 200, resp.text
    assert session.revoked
    assert booths.get_booth_sync(booth_id) is None


@pytest.mark.parametrize(
    "path", ["/api/v1/events/main/rooms/hall/booths/es", "/api/v1/events/main/rooms/hall", "/api/v1/events/main"]
)
async def test_api_v1_delete_closes_a_socket_opened_before_the_commit(site, monkeypatch, open_socket, path):
    """The booth row is there until the commit, so a socket can connect after the revoke that runs before it."""
    booth_id = site["booth_ids"]["es"]
    sockets = []
    real_commit = AsyncSession.commit

    async def commit(self):
        sockets.append(open_socket(booth_id))
        await real_commit(self)

    monkeypatch.setattr(AsyncSession, "commit", commit)
    async with _client() as c:
        resp = await c.delete(path, headers=API_HEADERS)
    assert resp.status_code in (200, 204)
    assert sockets
    for ws, session in sockets:
        assert ws.closed and session.revoked
    assert booths.get_booth_sync(booth_id) is None


LEGACY_DELETE_PATHS = {
    "room_id": "/api/events/main/rooms/{hall}/booths/es",
    "eventyay_room_id": "/api/events/main/eventyay-rooms/hall/booths/es",
}


@pytest.mark.parametrize("route", sorted(LEGACY_DELETE_PATHS))
async def test_legacy_booth_delete_ends_the_booth_and_closes_its_sockets(site, open_socket, route):
    ids = site["booth_ids"]
    ws, session = open_socket(ids["es"])
    async with _client() as c:
        resp = await c.delete(
            LEGACY_DELETE_PATHS[route].format(hall=site["hall"]), headers=ORIGIN, cookies=site["cookies"]
        )
    assert resp.status_code == 204, resp.text
    assert ws.closed and session.revoked
    changes = await booths.take_changes()
    await _assert_ended(ids["es"], changes)
    for code in ("fr", "de", "it"):
        _assert_running(ids[code], changes)


async def _drain_cleanups() -> None:
    while revocation._cleanup_tasks:
        await asyncio.gather(*revocation._cleanup_tasks)


async def test_deleted_booth_cleanup_finishes_when_the_request_is_cancelled(site, monkeypatch):
    booth_id = site["booth_ids"]["es"]
    entered, release = asyncio.Event(), asyncio.Event()
    real_close = manager.close_booth_sessions

    async def slow_close(bid):
        entered.set()
        await release.wait()
        await real_close(bid)

    monkeypatch.setattr(revocation.manager, "close_booth_sessions", slow_close)
    request = asyncio.create_task(revocation.finish_deleted_booths([("main", site["hall"], "es")]))
    await entered.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    release.set()
    await _drain_cleanups()
    await _assert_ended(booth_id, await booths.take_changes())


async def test_deleted_booth_cleanup_is_bounded_and_releases_the_worker_slot_later(site, monkeypatch):
    booth_id = site["booth_ids"]["es"]
    entered, release = asyncio.Event(), asyncio.Event()
    real_stop = revocation.stop_transcription_worker

    async def hung_stop(bid):
        entered.set()
        await release.wait()
        await real_stop(bid)

    monkeypatch.setattr(revocation, "stop_transcription_worker", hung_stop)
    await asyncio.wait_for(revocation.finish_deleted_booths([("main", site["hall"], "es")], timeout=0.05), 5)
    await asyncio.wait_for(entered.wait(), 5)
    assert booths.get_booth_sync(booth_id) is None
    assert booth_id in active_workers
    release.set()
    await _drain_cleanups()
    assert booth_id not in active_workers


async def test_a_failure_on_one_deleted_booth_does_not_skip_the_others(site, monkeypatch):
    ids = site["booth_ids"]
    real_close = manager.close_booth_sessions

    async def close(bid):
        if bid == ids["es"]:
            raise RuntimeError("socket close failed")
        await real_close(bid)

    monkeypatch.setattr(revocation.manager, "close_booth_sessions", close)
    with pytest.raises(RuntimeError):
        await revocation.end_deleted_booths([("main", site["hall"], "es"), ("main", site["hall"], "fr")])
    changes = await booths.take_changes()
    for code in ("es", "fr"):
        await _assert_ended(ids[code], changes)
    _assert_running(ids["de"], changes)


async def test_a_slow_delete_answers_only_after_the_booth_leaves_memory(site, monkeypatch):
    booth_id = site["booth_ids"]["es"]
    channel = make_mediamtx_path("main", site["hall"], "es")
    real_close = manager.close_booth_sessions

    async def slow_close(bid):
        await asyncio.sleep(0.2)
        await real_close(bid)

    monkeypatch.setattr(revocation.manager, "close_booth_sessions", slow_close)
    await revocation.finish_deleted_booths([("main", site["hall"], "es")], timeout=0.05)
    assert booths.get_booth_sync(booth_id) is None
    # A booth recreated after the response must keep its state once the old cleanup finishes.
    await booths.join_participant(booth_id, "Bea", INTERPRETER, "es", channel, room_id=site["hall"], joined_by="new")
    await _drain_cleanups()
    assert booths.get_booth_sync(booth_id) is not None
