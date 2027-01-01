from __future__ import annotations

import asyncio
import json
import struct
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from fastapi_app import app
from portal import program_ingest as ingest
from portal.auth import create_user_token, decode_token, generate_admin_csrf_token
from portal.config import settings
from portal.database import configure, create_user, dispose, get_session, init_db
from portal.models import Event, Room, RoomTranslationLanguage, TranscriptSegment
from portal.transcription.aggregator import CaptionAggregator
from portal.transcription.worker import active_workers
from portal.websockets.manager import tts_manager


@pytest.fixture
async def environment(monkeypatch):
    configure("sqlite+aiosqlite://")
    await init_db()
    monkeypatch.setattr(settings, "program_ingest_enabled", True)
    monkeypatch.setattr(settings, "mediamtx_auth_hook_secret", "")
    monkeypatch.setattr(settings, "debug", True)
    monkeypatch.setattr(settings, "program_ingest_disconnect_grace_secs", 0)
    ingest.health.clear()
    ingest.failures.clear()
    ingest.room_locks.clear()
    media = {}
    calls = []

    def control(request):
        calls.append((request.method, request.url.path))
        if "/paths/list" in request.url.path:
            items = list(media.values())
            return httpx.Response(200, json={"pageCount": 1 if items else 0, "itemCount": len(items), "items": items})
        if "/paths/get/" in request.url.path:
            name = request.url.path.split("/paths/get/")[1]
            return httpx.Response(200, json=media[name]) if name in media else httpx.Response(404)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(control)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        start, stop = AsyncMock(), AsyncMock()

        async def started(**kwargs):
            ingest.audio_progress[kwargs["booth_id"]] = asyncio.get_running_loop().time()

        start.side_effect = started
        monkeypatch.setattr(ingest, "start_transcription_worker", start)
        monkeypatch.setattr(ingest, "stop_transcription_worker", stop)
        async with get_session() as session:
            admin = await create_user(
                session,
                email="program-admin@example.com",
                display_name="Program Admin",
                email_verified=True,
                is_admin=True,
            )
            event = Event(slug="program-test", display_name="Program Test")
            session.add(event)
            await session.flush()
            rooms = [
                Room(
                    event_id=event.id,
                    display_name=f"Room {n}",
                    floor_transcription_enabled=True,
                    floor_language_code="en",
                )
                for n in range(2)
            ]
            session.add_all(rooms)
        admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
        session_id = decode_token(admin_token)["jti"]
        csrf_token = generate_admin_csrf_token(str(session_id))

        session_id = decode_token(admin_token)["jti"]
        csrf_token = generate_admin_csrf_token(str(session_id))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url="http://test",
            cookies={"user_token": admin_token, "admin_csrf": csrf_token},
            headers={"X-CSRF-Token": csrf_token},
        ) as client:
            yield client, event, rooms, media, calls, start, stop, csrf_token
    ingest.health.clear()
    ingest.failures.clear()
    ingest.room_locks.clear()
    ingest.audio_progress.clear()
    await dispose()


def admin_url(event, room):
    return f"/admin/events/{event.id}/rooms/{room.id}/program-ingest"


async def enable(client, event, room):
    response = await client.post(admin_url(event, room), json={"action": "enable"})
    assert response.status_code == 200, response.text
    return response.json()["secret"]


def credentials(room, token, **overrides):
    return {
        "action": "publish",
        "path": f"program-test/{room.id}/floor",
        "protocol": "webrtc",
        "token": token,
        "id": str(uuid4()),
        "ip": "198.51.100.7",
        **overrides,
    }


@pytest.mark.anyio
async def test_media_auth_requires_shared_hook_secret(environment, monkeypatch):
    client, event, rooms, *_ = environment
    room = rooms[0]
    token = await enable(client, event, room)
    monkeypatch.setattr(settings, "debug", False)
    monkeypatch.setattr(settings, "mediamtx_auth_hook_secret", "control-plane-secret")
    payload = credentials(room, token)

    assert (await client.post("/internal/media-auth", json=payload)).status_code == 401
    assert (await client.post("/internal/media-auth?key=wrong", json=payload)).status_code == 401
    assert (await client.post("/internal/media-auth?key=control-plane-secret", json=payload)).status_code == 204


@pytest.mark.anyio
async def test_room_ownership_lock_does_not_block_other_room_authorization(environment):
    client, event, rooms, *_ = environment
    tokens = [await enable(client, event, room) for room in rooms]
    held_lock = ingest.room_lock(rooms[0].id)
    await held_lock.acquire()
    try:
        response = await asyncio.wait_for(
            client.post("/internal/media-auth", json=credentials(rooms[1], tokens[1])),
            timeout=1,
        )
    finally:
        held_lock.release()
    assert response.status_code == 204


@pytest.mark.anyio
async def test_enable_tolerates_absent_floor_bot_but_not_http_rejection(environment, monkeypatch):
    client, event, rooms, media, *_ = environment
    room = rooms[0]

    def absent_bot(request):
        if request.url.host == "floor-bot":
            raise httpx.ConnectError("not running", request=request)
        if "/paths/get/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json={"items": list(media.values())})

    async with httpx.AsyncClient(transport=httpx.MockTransport(absent_bot)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        response = await client.post(admin_url(event, room), json={"action": "enable"})
    assert response.status_code == 200
    assert response.json()["secret"]

    async with get_session() as session:
        saved = await session.get(Room, room.id)
        saved.floor_source = "jitsi_bot"

    def rejecting_bot(request):
        if request.url.host == "floor-bot":
            return httpx.Response(503, request=request)
        return httpx.Response(200, json={"items": []}, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(rejecting_bot)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        response = await client.post(admin_url(event, room), json={"action": "enable"})
    assert response.status_code == 502


@pytest.mark.anyio
async def test_revoke_is_durable_when_kick_404_leaves_same_source_live(environment, monkeypatch):
    client, event, rooms, media, *_ = environment
    room = rooms[0]
    token = await enable(client, event, room)
    auth = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=auth)).status_code == 204
    media[auth["path"]] = {
        "name": auth["path"],
        "ready": True,
        "source": {"type": "webRTCSession", "id": auth["id"]},
        "tracks": ["Opus"],
        "bytesReceived": 10,
    }

    def missing_kick_endpoint(request):
        if "/kick/" in request.url.path:
            return httpx.Response(404, request=request)
        if "/paths/get/" in request.url.path:
            return httpx.Response(200, json=media[auth["path"]], request=request)
        return httpx.Response(200, json={}, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(missing_kick_endpoint)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        response = await client.post(admin_url(event, room), json={"action": "revoke"})
    assert response.status_code == 202
    assert response.json() == {"secret": None, "cleanup_pending": True}
    async with get_session() as session:
        saved = await session.get(Room, room.id)
        assert not ingest.key_valid(saved, token)
    assert (await client.post("/internal/media-auth", json=auth)).status_code == 401


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["connection", "http", "json", "schema"])
async def test_media_control_failure_returns_503_without_replacing_reservation(environment, monkeypatch, failure):
    client, event, rooms, *_ = environment
    room = rooms[0]
    token = await enable(client, event, room)
    original = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=original)).status_code == 204
    ingest.health.clear()  # Force the persisted reservation's control-plane check.

    def unavailable(request):
        if failure == "connection":
            raise httpx.ConnectError("upstream details", request=request)
        if failure == "http":
            return httpx.Response(502, text="upstream details")
        if failure == "json":
            return httpx.Response(200, text="not JSON")
        return httpx.Response(200, json={"name": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        response = await client.post("/internal/media-auth", json=credentials(room, token))
    assert response.status_code == 503
    assert response.json() == {"detail": "Media control unavailable"}
    async with get_session() as session:
        saved = await session.get(Room, room.id)
        assert saved.program_session_id == original["id"]


@pytest.mark.anyio
async def test_only_sync_actions_change_saved_offset(environment):
    client, event, rooms, *_ = environment
    room = rooms[0]
    url = admin_url(event, room)
    assert (await client.post(url, json={"action": "sync", "sync_offset_ms": 6500})).status_code == 200
    for action in ["enable", "rotate", "revoke", "disable"]:
        # Omitted/default and explicit offsets on credential actions are ignored.
        for offset in [{}, {"sync_offset_ms": 100}]:
            if action in {"rotate", "revoke"}:
                await enable(client, event, room)
            assert (await client.post(url, json={"action": action, **offset})).status_code == 200
            assert (await client.get(url)).json()["sync_offset_ms"] == 6500
    assert (await client.post(url, json={"action": "sync", "sync_offset_ms": 9000})).status_code == 200
    assert (await client.get(url)).json()["sync_offset_ms"] == 9000


@pytest.mark.anyio
async def test_credentials_scope_rotation_expiry_and_no_leaks(environment, caplog):
    client, event, rooms, *_ = environment
    room, other = rooms
    token = await enable(client, event, room)
    url = admin_url(event, room)
    status = await client.get(url)
    assert token not in status.text and "program_key_hash" not in status.text
    assert status.headers["cache-control"] == "no-store"
    async with get_session() as session:
        saved = await session.get(Room, room.id)
        assert saved.program_key_hash == ingest.digest_program_secret(token)
    valid = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=valid)).status_code == 204
    for payload in [credentials(other, token), credentials(room, "wrong"), credentials(room, token, query="token=x")]:
        assert (await client.post("/internal/media-auth", json=payload)).status_code == 401
    for malformed_path in [f"program-test/{room.id}/FLOOR", f"program-test/{room.id}/floor/"]:
        assert (
            await client.post("/internal/media-auth", json=credentials(room, token, path=malformed_path))
        ).status_code == 403
    response = await client.post(url, json={"action": "rotate"})
    replacement = response.json()["secret"]
    assert replacement != token
    assert (await client.post("/internal/media-auth", json=valid)).status_code == 401
    assert (await client.post("/internal/media-auth", json=credentials(room, replacement))).status_code == 204
    await client.post(url, json={"action": "revoke"})
    assert (await client.post("/internal/media-auth", json=credentials(room, replacement))).status_code == 401
    token = (await client.post(url, json={"action": "rotate"})).json()["secret"]
    async with get_session() as session:
        saved = await session.get(Room, room.id)
        saved.program_key_expires_at = ingest.utc_now() - timedelta(seconds=1)
    assert (await client.post("/internal/media-auth", json=credentials(room, token))).status_code == 401
    assert token not in caplog.text and replacement not in caplog.text


@pytest.mark.anyio
async def test_auth_throttling_and_anonymous_floor_denial(environment):
    client, event, rooms, *_ = environment
    await enable(client, event, rooms[0])
    for _ in range(10):
        assert (await client.post("/internal/media-auth", json=credentials(rooms[0], ""))).status_code == 401
    assert (await client.post("/internal/media-auth", json=credentials(rooms[0], ""))).status_code == 429
    assert (await client.post("/internal/media-auth", json={"token": "secret"})).status_code == 401
    # Interpreter booth paths share the throttle and no longer bypass authorization (#783).
    assert (
        await client.post("/internal/media-auth", json=credentials(rooms[0], "", path="program-test/1/fr"))
    ).status_code == 429


@pytest.mark.anyio
async def test_owner_guard_csrf_and_cross_event(environment):
    client, event, rooms, *_rest, csrf_token = environment
    url = admin_url(event, rooms[0])
    admin_token = client.cookies.get("user_token")
    client.cookies.clear()

    assert (await client.post(url, json={"action": "enable"})).status_code == 403

    client.cookies.set("user_token", admin_token)
    client.cookies.set("admin_csrf", csrf_token)

    assert (
        await client.post(
            url,
            json={"action": "enable"},
            headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf_token},
        )
    ).status_code == 403

    assert (
        await client.post(
            url.replace(f"events/{event.id}", "events/999"),
            json={"action": "enable"},
            headers={"X-CSRF-Token": csrf_token},
        )
    ).status_code == 404


@pytest.mark.anyio
async def test_source_conflict_capacity_and_recovery(environment, monkeypatch):
    client, event, rooms, media, calls, start, stop, *_ = environment
    room = rooms[0]
    token = await enable(client, event, room)
    auth = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=auth)).status_code == 204
    assert (await client.post("/internal/media-auth", json=credentials(room, token))).status_code == 409
    assert (await client.post(f"/api/rooms/{room.id}/floor-transcription/start")).status_code == 409
    assert (
        await client.post("/internal/media-auth", json=credentials(room, "", protocol="rtsp", ip="172.18.0.2"))
    ).status_code == 401
    token2 = await enable(client, event, rooms[1])
    monkeypatch.setattr(settings, "program_ingest_max_rooms", 1)
    assert (await client.post("/internal/media-auth", json=credentials(rooms[1], token2))).status_code == 503
    media[auth["path"]] = {
        "name": auth["path"],
        "ready": True,
        "source": {"type": "webRTCSession", "id": auth["id"]},
        "tracks": ["H264", "Opus"],
        "bytesReceived": 1024,
    }
    calls.clear()
    await ingest.reconcile_once()
    assert calls == [("GET", "/v3/paths/list")]
    assert start.call_args.kwargs["room_id"] == room.id
    assert not any(path.endswith("/start") for _, path in calls)
    assert (await client.get(admin_url(event, room))).json()["state"] == "processing"
    # Reconstruct volatile state as on portal restart. Persistent ownership survives.
    ingest.health.clear()
    await ingest.reconcile_once()
    assert (await client.get(admin_url(event, room))).json()["state"] == "processing"
    media.clear()
    await ingest.reconcile_once()
    stop.assert_any_await(f"program-test-{room.id}-floor")
    assert (await client.get(admin_url(event, room))).json()["state"] == "disconnected"
    assert (await client.post("/internal/media-auth", json=credentials(room, token))).status_code == 204


@pytest.mark.anyio
async def test_reconnect_reuses_room_worker_without_duplicate_start(environment):
    client, event, rooms, media, calls, start, stop, *_ = environment
    room = rooms[0]
    token = await enable(client, event, room)
    stop_before = stop.await_count
    auth = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=auth)).status_code == 204
    path = auth["path"]
    media[path] = {
        "name": path,
        "ready": True,
        "source": {"type": "webRTCSession", "id": auth["id"]},
        "tracks": ["Opus"],
        "bytesReceived": 10,
    }
    await ingest.reconcile_once()
    first_count = start.await_count
    media.clear()
    await ingest.reconcile_once()
    assert stop.await_count == stop_before + 1
    reconnect = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=reconnect)).status_code == 204
    media[path] = {
        "name": path,
        "ready": True,
        "source": {"type": "webRTCSession", "id": reconnect["id"]},
        "tracks": ["Opus"],
        "bytesReceived": 20,
    }
    await ingest.reconcile_once()
    assert start.await_count == first_count + 1


@pytest.mark.anyio
async def test_reconnect_does_not_reuse_stale_worker_start_time(environment, monkeypatch):
    client, event, rooms, media, _, start, stop, *_ = environment
    room = rooms[0]
    monkeypatch.setattr(settings, "program_ingest_stall_secs", 10)
    token = await enable(client, event, room)
    auth = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=auth)).status_code == 204
    path = auth["path"]
    media[path] = {
        "name": path,
        "ready": True,
        "source": {"type": "webRTCSession", "id": auth["id"]},
        "tracks": ["Opus"],
        "bytesReceived": 10,
    }
    await ingest.reconcile_once()
    ingest.health[room.id].worker_started_at = ingest.time.monotonic() - 11

    media.clear()
    ingest.audio_progress.pop(f"program-test-{room.id}-floor", None)
    await ingest.reconcile_once()
    stop_count = stop.await_count

    reconnect = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=reconnect)).status_code == 204
    start.side_effect = None  # Real ffmpeg does not report PCM in the same reconciliation tick.
    media[path] = {
        "name": path,
        "ready": True,
        "source": {"type": "webRTCSession", "id": reconnect["id"]},
        "tracks": ["Opus"],
        "bytesReceived": 20,
    }
    await ingest.reconcile_once()

    assert ingest.health[room.id].state == "receiving"
    assert stop.await_count == stop_count


@pytest.mark.anyio
async def test_reconnect_gets_fresh_negotiation_grace_after_previous_grace_elapsed(environment, monkeypatch):
    client, event, rooms, *_ = environment
    room = rooms[0]
    monkeypatch.setattr(settings, "program_ingest_disconnect_grace_secs", 30)
    token = await enable(client, event, room)
    original = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=original)).status_code == 204

    # Reproduce a reservation whose publisher never completed negotiation and
    # whose grace period elapsed. Reconciliation clears the DB reservation but
    # deliberately keeps room health for the status surface.
    elapsed = ingest.time.monotonic() - 31
    ingest.health[room.id].reservation_started_at = elapsed
    ingest.health[room.id].missing_since = elapsed
    await ingest.reconcile_once()
    async with get_session() as session:
        saved = await session.get(Room, room.id)
        assert saved.program_session_id is None

    reconnect = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=reconnect)).status_code == 204
    await ingest.reconcile_once()

    async with get_session() as session:
        saved = await session.get(Room, room.id)
        assert saved.program_session_id == reconnect["id"]


@pytest.mark.anyio
async def test_video_only_and_two_room_isolation(environment):
    client, event, rooms, media, _, start, _, *_ = environment
    for room in rooms:
        token = await enable(client, event, room)
        auth = credentials(room, token)
        assert (await client.post("/internal/media-auth", json=auth)).status_code == 204
        media[auth["path"]] = {
            "name": auth["path"],
            "ready": True,
            "source": {"type": "webRTCSession", "id": auth["id"]},
            "tracks": ["H264"] if room.id == rooms[0].id else ["Opus"],
            "bytesReceived": 50,
        }
    ingest.health.setdefault(rooms[0].id, ingest.IngestHealth()).worker_started_at = ingest.time.monotonic() - 30
    await ingest.reconcile_once()
    assert start.await_count == 1
    assert start.call_args.kwargs["room_id"] == rooms[1].id
    assert (await client.get(admin_url(event, rooms[0]))).json()["state"] == "degraded"
    assert "Opus" in (await client.get(admin_url(event, rooms[0]))).json()["reason"]
    assert ingest.health[rooms[0].id].worker_started_at is None


@pytest.mark.anyio
async def test_program_final_pipeline_preserves_timing_and_multiple_languages(room_has_voice, environment, monkeypatch):
    client, event, rooms, *_ = environment
    room = rooms[0]
    await enable(client, event, room)
    async with get_session() as session:
        saved = await session.get(Room, room.id)
        saved.program_sync_offset_ms = 5000
        saved.floor_translation_enabled = True
        saved.floor_translation_provider = "local"
        saved.floor_translation_model = "test"
        for code, name in [("fr", "French"), ("es", "Spanish")]:
            session.add(RoomTranslationLanguage(room_id=room.id, language_code=code, language_name=name, enabled=True))
    from portal.translations.worker import TranslationWorker

    monkeypatch.setattr(TranslationWorker, "_call_llm", AsyncMock(return_value="translated"))
    synth = AsyncMock(return_value=b"\x00\x01")
    monkeypatch.setattr("portal.tts.worker.synthesize", synth)
    frames = []

    class Listener:
        async def send_bytes(self, data):
            length = struct.unpack(">I", data[1:5])[0]
            frames.append((json.loads(data[5 : 5 + length]), data[5 + length :]))

    booth = f"program-test-{room.id}-floor"
    listener = Listener()
    for lang in ["fr", "es"]:
        tts_manager._rooms[tts_manager._get_key(room.id, lang, booth)] = {listener}
    try:
        callback = AsyncMock()
        aggregator = CaptionAggregator(callback, room.id)
        await aggregator.handle_partial(booth, "hello")
        assert not synth.called
        await aggregator.handle_final(booth, "hello world")
        for _ in range(100):
            if len(frames) == 4:
                break
            await asyncio.sleep(0.01)
        assert len(frames) == 4
        final = [call.args[1] for call in callback.call_args_list if call.args[1].get("status") == "final"][0]
        assert all(
            header["segment_id"] == final["segment_id"] and header["seq"] == final["seq"] for header, _ in frames
        )
        assert all(header["sync_offset_ms"] == 5000 for header, _ in frames)
        assert frames[0][1] == b""
        assert synth.await_count == 2
        async with get_session() as session:
            from sqlalchemy import select

            assert len(list(await session.scalars(select(TranscriptSegment)))) == 1
        # A fresh aggregator (provider reconnect) must not reset the room sequence.
        second = CaptionAggregator(callback, room.id)
        await second.handle_final(booth, "next")
        finals = [call.args[1] for call in callback.call_args_list if call.args[1].get("status") == "final"]
        assert finals[-1]["seq"] == final["seq"] + 1
        await asyncio.sleep(0.05)
    finally:
        for lang in ["fr", "es"]:
            tts_manager._rooms.pop(tts_manager._get_key(room.id, lang, booth), None)


@pytest.mark.anyio
async def test_deleted_event_room_worker_is_stopped(environment, monkeypatch):
    client, event, rooms, media, _, start, stop, *_ = environment
    room = rooms[0]
    token = await enable(client, event, room)
    auth = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=auth)).status_code == 204
    media[auth["path"]] = {
        "name": auth["path"],
        "ready": True,
        "source": {"type": "webRTCSession", "id": auth["id"]},
        "tracks": ["Opus"],
        "bytesReceived": 10,
    }
    await ingest.reconcile_once()
    assert start.await_count == 1
    monkeypatch.setitem(active_workers, f"program-test-{room.id}-floor", object())  # the running worker

    async with get_session() as session:
        db_event = await session.get(Event, event.id)
        db_event.deleted_at = datetime.now(timezone.utc)

    start.reset_mock()
    stop.reset_mock()
    await ingest.reconcile_once()
    start.assert_not_awaited()
    stop.assert_awaited_once_with(f"program-test-{room.id}-floor")
    assert room.id not in ingest.health


@pytest.mark.anyio
async def test_deleted_event_worker_is_stopped_while_media_listing_fails(environment, monkeypatch):
    client, event, rooms, media, _, start, stop, *_ = environment
    room = rooms[0]
    token = await enable(client, event, room)
    auth = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=auth)).status_code == 204
    media[auth["path"]] = {
        "name": auth["path"],
        "ready": True,
        "source": {"type": "webRTCSession", "id": auth["id"]},
        "tracks": ["Opus"],
        "bytesReceived": 10,
    }
    await ingest.reconcile_once()
    assert start.await_count == 1
    monkeypatch.setitem(active_workers, f"program-test-{room.id}-floor", object())  # the running worker

    async with get_session() as session:
        other = Event(slug="other-event", display_name="Other Event")
        session.add(other)
        await session.flush()
        session.add(Room(event_id=other.id, display_name="Other Room", floor_source="program_ingest"))
        db_event = await session.get(Event, event.id)
        db_event.deleted_at = datetime.now(timezone.utc)

    # Another room is still active, so the media paths are requested, and that request fails.
    monkeypatch.setattr(ingest, "media_paths", AsyncMock(side_effect=httpx.ConnectError("media down")))
    stop.reset_mock()
    await ingest.reconcile_once()
    stop.assert_awaited_once_with(f"program-test-{room.id}-floor")


@pytest.mark.anyio
async def test_deleted_event_worker_is_stopped_after_its_health_record_is_dropped(environment, monkeypatch):
    client, event, rooms, media, _, start, stop, *_ = environment
    room = rooms[0]
    booth_id = f"program-test-{room.id}-floor"
    token = await enable(client, event, room)
    auth = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=auth)).status_code == 204
    media[auth["path"]] = {
        "name": auth["path"],
        "ready": True,
        "source": {"type": "webRTCSession", "id": auth["id"]},
        "tracks": ["Opus"],
        "bytesReceived": 10,
    }
    await ingest.reconcile_once()
    assert start.await_count == 1
    monkeypatch.setitem(active_workers, booth_id, object())  # the running worker
    # close_sender_session drops the room's health record without stopping its worker.
    ingest.health.pop(room.id, None)

    async with get_session() as session:
        db_event = await session.get(Event, event.id)
        db_event.deleted_at = datetime.now(timezone.utc)

    stop.reset_mock()
    await ingest.reconcile_once()
    stop.assert_awaited_once_with(booth_id)


async def soft_delete(event):
    async with get_session() as session:
        (await session.get(Event, event.id)).deleted_at = datetime.now(timezone.utc)


async def connect_whip(client, event, room, media):
    token = await enable(client, event, room)
    auth = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=auth)).status_code == 204
    media[auth["path"]] = {
        "name": auth["path"],
        "ready": True,
        "source": {"type": "webRTCSession", "id": auth["id"]},
        "tracks": ["Opus"],
        "bytesReceived": 10,
    }
    return token, auth


@pytest.mark.anyio
@pytest.mark.parametrize("delete_room_only", [True, False])
async def test_worker_of_a_room_deleted_outright_is_stopped(environment, monkeypatch, delete_room_only):
    """The admin pages delete the rows, so there is no deleted_at to find the room by (#1311)."""
    client, event, rooms, media, _, start, stop, *_ = environment
    room, other = rooms
    await connect_whip(client, event, room, media)
    await connect_whip(client, event, other, media)
    await ingest.reconcile_once()
    assert start.await_count == 2
    booth_id, other_booth_id = f"program-test-{room.id}-floor", f"program-test-{other.id}-floor"
    monkeypatch.setitem(active_workers, booth_id, object())  # the running worker
    monkeypatch.setitem(active_workers, other_booth_id, object())  # another room's worker

    delete_url = (
        f"/admin/events/{event.id}/rooms/{room.id}/delete" if delete_room_only else f"/admin/events/{event.id}/delete"
    )
    assert (await client.post(delete_url)).status_code == 303
    stop.reset_mock()
    await ingest.reconcile_once()
    stopped = [call.args[0] for call in stop.await_args_list]
    assert stopped == ([booth_id] if delete_room_only else sorted([booth_id, other_booth_id]))


@pytest.mark.anyio
async def test_worker_of_a_deleted_room_is_stopped_when_another_event_reuses_its_id(environment, monkeypatch):
    """SQLite can hand a deleted room's id to the next room created, here in another event."""
    client, event, rooms, media, _, start, stop, *_ = environment
    room = rooms[0]
    await connect_whip(client, event, room, media)
    await ingest.reconcile_once()
    booth_id = f"program-test-{room.id}-floor"
    monkeypatch.setitem(active_workers, booth_id, object())  # the running worker
    assert (await client.post(f"/admin/events/{event.id}/rooms/{room.id}/delete")).status_code == 303
    async with get_session() as session:
        other = Event(slug="other-event", display_name="Other")
        session.add(other)
        await session.flush()
        session.add(Room(id=room.id, event_id=other.id, display_name="Reused", floor_source="program_ingest"))
    # The new room's own worker shares the room id and must keep running.
    monkeypatch.setitem(active_workers, f"other-event-{room.id}-floor", object())
    # Its settings live in the shared health record, which stopping the old worker must not clear.
    replacement_config = ("local", "tiny", "en")
    ingest.health.setdefault(room.id, ingest.IngestHealth()).worker_config = replacement_config
    stop.reset_mock()
    await ingest.stop_deleted_event_workers()
    assert [call.args[0] for call in stop.await_args_list] == [booth_id]
    assert ingest.health[room.id].worker_config == replacement_config


@pytest.mark.anyio
@pytest.mark.parametrize(("floor_source", "stopped"), [("jitsi_bot", True), ("program_ingest", False)])
async def test_worker_of_a_deleted_room_when_the_same_event_reuses_its_id(
    environment, monkeypatch, floor_source, stopped
):
    """In the same event a reused id gives the same booth id, so the new room's settings decide."""
    client, event, rooms, media, _, start, stop, *_ = environment
    room = rooms[0]
    await connect_whip(client, event, room, media)
    await ingest.reconcile_once()
    booth_id = f"program-test-{room.id}-floor"
    monkeypatch.setitem(active_workers, booth_id, object())  # the running worker
    assert (await client.post(f"/admin/events/{event.id}/rooms/{room.id}/delete")).status_code == 303
    async with get_session() as session:
        session.add(Room(id=room.id, event_id=event.id, display_name="Replacement", floor_source=floor_source))
    stop.reset_mock()
    await ingest.stop_deleted_event_workers()
    assert [call.args[0] for call in stop.await_args_list] == ([booth_id] if stopped else [])


@pytest.mark.anyio
async def test_deleted_event_publisher_is_kicked_and_reservation_released(environment):
    client, event, rooms, media, calls, *_ = environment
    room = rooms[0]
    token, auth = await connect_whip(client, event, room, media)
    await ingest.reconcile_once()
    await soft_delete(event)

    calls.clear()
    await ingest.reconcile_once()
    assert ("POST", f"/v3/webrtcsessions/kick/{auth['id']}") in calls
    async with get_session() as session:
        assert (await session.get(Room, room.id)).program_session_id is None
    # The same encoder reconnecting is refused, so the reservation cannot be taken back.
    retry = credentials(room, token)
    assert (await client.post("/internal/media-auth", json=retry)).status_code == 401


@pytest.mark.anyio
async def test_deleted_event_reservation_is_kept_until_the_kick_succeeds(environment, monkeypatch):
    client, event, rooms, media, *_ = environment
    room = rooms[0]
    await connect_whip(client, event, room, media)
    await ingest.reconcile_once()
    await soft_delete(event)

    with monkeypatch.context() as patch:
        patch.setattr(ingest, "kick", AsyncMock(side_effect=httpx.ConnectError("media down")))
        await ingest.reconcile_once()
    async with get_session() as session:
        assert (await session.get(Room, room.id)).program_session_id is not None

    await ingest.reconcile_once()
    async with get_session() as session:
        assert (await session.get(Room, room.id)).program_session_id is None


@pytest.mark.anyio
async def test_deleted_event_feed_is_released_while_media_listing_fails(environment, monkeypatch):
    client, event, rooms, media, calls, _, stop, *_ = environment
    room = rooms[0]
    token, auth = await connect_whip(client, event, room, media)
    await ingest.reconcile_once()
    monkeypatch.setitem(active_workers, f"program-test-{room.id}-floor", object())  # the running worker
    async with get_session() as session:
        other = Event(slug="other-event", display_name="Other Event")
        session.add(other)
        await session.flush()
        session.add(Room(event_id=other.id, display_name="Other Room", floor_source="program_ingest"))
    await soft_delete(event)

    # Another room is still active, so the media paths are requested, and that request fails.
    monkeypatch.setattr(ingest, "media_paths", AsyncMock(side_effect=httpx.ConnectError("media down")))
    calls.clear()
    stop.reset_mock()
    await ingest.reconcile_once()
    stop.assert_awaited_once_with(f"program-test-{room.id}-floor")
    assert ("POST", f"/v3/webrtcsessions/kick/{auth['id']}") in calls
    async with get_session() as session:
        assert (await session.get(Room, room.id)).program_session_id is None
    assert (await client.post("/internal/media-auth", json=credentials(room, token))).status_code == 401


@pytest.mark.anyio
async def test_paginated_media_paths_keep_later_page_publisher_processing(environment, monkeypatch):
    client, event, rooms, media, calls, start, stop, *_ = environment
    room = rooms[0]
    monkeypatch.setattr(settings, "program_ingest_disconnect_grace_secs", 15.0)
    clock = [1000.0]
    monkeypatch.setattr(ingest.time, "monotonic", lambda: clock[0])

    async def fake_start(**kwargs):
        ingest.audio_progress[kwargs["booth_id"]] = clock[0]
        return True

    start.side_effect = fake_start
    _, auth = await connect_whip(client, event, room, media)
    active_item = media[auth["path"]]
    page0_items = [
        {"name": f"other-event/{idx}/floor", "ready": True, "tracks": ["Opus"], "bytesReceived": idx}
        for idx in range(1000)
    ]
    list_pages = []

    def paginated_control(request):
        calls.append((request.method, request.url.path))
        if "/paths/list" in request.url.path:
            page = request.url.params.get("page")
            list_pages.append((request.url.params.get("itemsPerPage"), page))
            if page == "0":
                return httpx.Response(200, json={"pageCount": 2, "itemCount": 1001, "items": page0_items})
            if page == "1":
                return httpx.Response(200, json={"pageCount": 2, "itemCount": 1001, "items": [active_item]})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(paginated_control)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        calls.clear()
        stop.reset_mock()
        await ingest.reconcile_once()
        assert (await client.get(admin_url(event, room))).json()["state"] == "processing"

        clock[0] += 16.0
        active_item["bytesReceived"] = 2048
        ingest.audio_progress[f"program-test-{room.id}-floor"] = clock[0]
        await ingest.reconcile_once()

    assert list_pages == [("1000", "0"), ("1000", "1")] * 4
    assert (await client.get(admin_url(event, room))).json()["state"] == "processing"
    assert stop.await_count == 0
    assert not any("/kick/" in path for _, path in calls)


@pytest.mark.anyio
async def test_paginated_media_paths_later_page_http_error_triggers_degraded_without_kick(environment, monkeypatch):
    client, event, rooms, media, calls, _, stop, *_ = environment
    room = rooms[0]
    _, auth = await connect_whip(client, event, room, media)
    await ingest.reconcile_once()
    assert (await client.get(admin_url(event, room))).json()["state"] == "processing"

    def failing_page_one(request):
        calls.append((request.method, request.url.path))
        if "/paths/list" in request.url.path:
            if request.url.params.get("page") == "0":
                return httpx.Response(
                    200,
                    json={
                        "pageCount": 2,
                        "itemCount": 2,
                        "items": [{"name": "other-event/1/floor", "ready": True, "tracks": ["Opus"]}],
                    },
                )
            return httpx.Response(500, text="mediamtx error")
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_page_one)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        calls.clear()
        stop.reset_mock()
        with pytest.raises(httpx.HTTPStatusError):
            await ingest.media_paths()
        await ingest.reconcile_once()

    status = (await client.get(admin_url(event, room))).json()
    assert status["state"] == "degraded"
    assert status["reason"] == "Media control unavailable; retrying automatically."
    assert stop.await_count == 0
    assert not any("/kick/" in path for _, path in calls)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body",
    [
        {"itemCount": 0, "items": []},
        {"pageCount": 1, "items": []},
        {"pageCount": 1, "itemCount": True, "items": []},
        {"pageCount": 1, "itemCount": "1", "items": []},
        {"pageCount": 1, "itemCount": -1, "items": []},
        {"pageCount": 0, "itemCount": 1, "items": []},
        {"pageCount": 1, "itemCount": 0, "items": []},
        {"pageCount": True, "items": []},
        {"pageCount": False, "items": []},
        {"pageCount": "2", "items": []},
        {"pageCount": -1, "items": []},
        {"pageCount": 0, "items": [{"name": "program-test/1/floor", "ready": True}]},
        {"pageCount": ingest.MEDIA_LIST_MAX_PAGES + 1, "items": []},
        {"pageCount": 1, "items": "not-a-list"},
        ["not-a-dict"],
    ],
)
async def test_media_paths_rejects_invalid_pagination_metadata(environment, monkeypatch, body):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    ) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        with pytest.raises(ValueError):
            await ingest.media_paths()


@pytest.mark.anyio
async def test_media_paths_handles_empty_paginated_list(environment, monkeypatch):
    seen_pages = []

    def handler(request):
        seen_pages.append((request.url.params.get("itemsPerPage"), request.url.params.get("page")))
        return httpx.Response(200, json={"pageCount": 0, "itemCount": 0, "items": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        assert await ingest.media_paths() == {}

    assert seen_pages == [("1000", "0")]


@pytest.mark.anyio
async def test_media_paths_rejects_inconsistent_page_count_across_pages(environment, monkeypatch):
    def handler(request):
        page = request.url.params.get("page")
        if page == "0":
            return httpx.Response(
                200,
                json={
                    "pageCount": 2,
                    "itemCount": 2,
                    "items": [{"name": "program-test/1/floor", "ready": True}],
                },
            )
        return httpx.Response(
            200,
            json={
                "pageCount": 3,
                "itemCount": 3,
                "items": [{"name": "program-test/2/floor", "ready": True}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        with pytest.raises(ValueError, match="Inconsistent MediaMTX path list pageCount"):
            await ingest.media_paths()


@pytest.mark.anyio
async def test_media_paths_rejects_inconsistent_item_count_across_pages(environment, monkeypatch):
    def handler(request):
        page = request.url.params.get("page")
        if page == "0":
            return httpx.Response(
                200,
                json={
                    "pageCount": 2,
                    "itemCount": 2,
                    "items": [{"name": "program-test/1/floor", "ready": True}],
                },
            )
        return httpx.Response(
            200,
            json={
                "pageCount": 2,
                "itemCount": 3,
                "items": [{"name": "program-test/2/floor", "ready": True}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        with pytest.raises(ValueError, match="Inconsistent MediaMTX path list itemCount"):
            await ingest.media_paths()


@pytest.mark.anyio
async def test_media_paths_rejects_collected_count_not_matching_item_count(environment, monkeypatch):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "pageCount": 1,
                "itemCount": 2,
                "items": [{"name": "program-test/1/floor", "ready": True}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        with pytest.raises(ValueError, match="Inconsistent MediaMTX path list itemCount"):
            await ingest.media_paths()


@pytest.mark.anyio
async def test_media_paths_retries_when_paths_shift_without_changing_page_count(environment, monkeypatch):
    scans = [
        {
            "0": [{"name": "program-test/1/floor", "ready": True}],
            "1": [{"name": "program-test/2/floor", "ready": True}],
        },
        {
            "0": [{"name": "program-test/2/floor", "ready": True}],
            "1": [{"name": "program-test/3/floor", "ready": True}],
        },
        {
            "0": [{"name": "program-test/2/floor", "ready": True}],
            "1": [{"name": "program-test/3/floor", "ready": True}],
        },
    ]
    seen = []

    def handler(request):
        page = request.url.params.get("page")
        scan_idx = len(seen) // 2
        seen.append((scan_idx, page))
        return httpx.Response(
            200,
            json={"pageCount": 2, "itemCount": 2, "items": scans[scan_idx][page]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        result = await ingest.media_paths()

    assert list(result) == ["program-test/2/floor", "program-test/3/floor"]
    assert len(seen) == 6


@pytest.mark.anyio
async def test_media_paths_raises_when_snapshot_retries_exhausted(environment, monkeypatch):
    requests = 0

    def handler(request):
        nonlocal requests
        scan_idx = requests // 2
        page = request.url.params.get("page")
        requests += 1
        offset = 1 if page == "0" else 2
        return httpx.Response(
            200,
            json={
                "pageCount": 2,
                "itemCount": 2,
                "items": [{"name": f"program-test/{scan_idx + offset}/floor", "ready": True}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        with pytest.raises(ValueError, match="Inconsistent MediaMTX path list snapshot"):
            await ingest.media_paths()

    assert requests == ingest.MEDIA_LIST_MAX_ATTEMPTS * 2


@pytest.mark.anyio
async def test_media_paths_enforces_single_overall_timeout_across_pages(environment, monkeypatch):
    client, event, rooms, media, *_ = environment
    room = rooms[0]
    await connect_whip(client, event, room, media)

    clock = [1000.0]
    monkeypatch.setattr(ingest.time, "monotonic", lambda: clock[0])
    timeouts = []

    def handler(request):
        timeouts.append(request.extensions["timeout"])
        page = request.url.params.get("page")
        if page == "0":
            clock[0] += 2.0
            return httpx.Response(
                200,
                json={
                    "pageCount": 2,
                    "itemCount": 2,
                    "items": [{"name": "program-test/1/floor", "ready": True}],
                },
            )
        clock[0] += 1.5
        return httpx.Response(
            200,
            json={
                "pageCount": 2,
                "itemCount": 2,
                "items": [{"name": "program-test/2/floor", "ready": True}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        with pytest.raises(httpx.TimeoutException):
            await ingest.media_paths()

        assert len(timeouts) == 2
        assert timeouts[0]["read"] == pytest.approx(ingest.MEDIA_CONTROL_TIMEOUT)
        assert timeouts[1]["read"] == pytest.approx(ingest.MEDIA_CONTROL_TIMEOUT - 2.0)

        clock[0] = 2000.0
        await ingest.reconcile_once()

    status = (await client.get(admin_url(event, room))).json()
    assert status["state"] == "degraded"
    assert status["reason"] == "Media control unavailable; retrying automatically."


@pytest.mark.parametrize("bad_tracks2", [1, 0, "Opus", {"codec": "Opus"}, False])
def test_media_path_rejects_invalid_tracks2(bad_tracks2):
    with pytest.raises(ValueError, match="Invalid MediaMTX path tracks2"):
        ingest.MediaPath.model_validate({"name": "z/floor", "tracks2": bad_tracks2})


def test_media_path_preserves_valid_and_empty_tracks2():
    assert ingest.MediaPath.model_validate(
        {"name": "z/floor", "tracks2": [{"codec": "Opus"}, {"codec": "H264"}]}
    ).tracks == ["Opus", "H264"]
    assert ingest.MediaPath.model_validate({"name": "z/floor", "tracks2": None}).tracks == []
    assert ingest.MediaPath.model_validate({"name": "z/floor"}).tracks == []


@pytest.mark.anyio
async def test_page_boundary_shift_across_matching_scans_does_not_disconnect_healthy_publisher(
    environment, monkeypatch
):
    client, event, rooms, media, _calls, _start, stop, _csrf = environment
    room = rooms[0]
    await enable(client, event, rooms[1])  # Idle room should not trigger /v3/paths/get/ lookups.
    _token, auth = await connect_whip(client, event, room, media)
    await ingest.reconcile_once()
    assert (await client.get(admin_url(event, room))).json()["state"] == "processing"
    target_path = auth["path"]
    active_item = dict(media[target_path])

    page0_items = [{"name": f"other/{idx:04d}/floor", "ready": True} for idx in range(1000)]
    shifted_later_item = {"name": "other/1000/floor", "ready": True}
    list_pages = []
    get_paths = []
    kicks = []

    def shifted_control(request):
        if "/kick/" in request.url.path:
            kicks.append(request.url.path)
            return httpx.Response(200, json={})
        if "/paths/list" in request.url.path:
            page = request.url.params.get("page")
            list_pages.append(page)
            if page == "0":
                return httpx.Response(200, json={"pageCount": 2, "itemCount": 1001, "items": page0_items})
            # Between page 0 and page 1, an earlier path is removed and a later path is added,
            # moving target_path into page 0 while page 1 still reports itemCount=1001, pageCount=2.
            return httpx.Response(200, json={"pageCount": 2, "itemCount": 1001, "items": [shifted_later_item]})
        if "/paths/get/" in request.url.path:
            name = request.url.path.split("/paths/get/")[1]
            get_paths.append(name)
            return httpx.Response(200, json=active_item) if name == target_path else httpx.Response(404)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(shifted_control)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        stop.reset_mock()
        await ingest.reconcile_once()

    assert list_pages == ["0", "1", "0", "1"]
    assert get_paths == [target_path]
    assert kicks == []
    assert not any(c.args[0] == f"program-test-{room.id}-floor" for c in stop.await_args_list)
    status = (await client.get(admin_url(event, room))).json()
    assert status["state"] == "processing"


@pytest.mark.anyio
async def test_genuinely_missing_publisher_still_disconnects_after_grace_and_verification(environment, monkeypatch):
    client, event, rooms, media, calls, _start, stop, _csrf = environment
    room = rooms[0]
    _token, auth = await connect_whip(client, event, room, media)
    target_path = auth["path"]

    clock = [1000.0]
    monkeypatch.setattr(ingest.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(settings, "program_ingest_disconnect_grace_secs", 10.0)
    await ingest.reconcile_once()
    assert (await client.get(admin_url(event, room))).json()["state"] == "processing"
    media.clear()
    calls.clear()
    stop.reset_mock()

    await ingest.reconcile_once()
    assert ("GET", f"/v3/paths/get/{target_path}") in calls
    stop.assert_not_awaited()
    assert (await client.get(admin_url(event, room))).json()["state"] == "disconnected"

    clock[0] += 5.0
    await ingest.reconcile_once()
    stop.assert_not_awaited()

    clock[0] += 6.0
    await ingest.reconcile_once()
    stop.assert_any_await(f"program-test-{room.id}-floor")
    async with get_session() as session:
        stored = await session.get(ingest.Room, room.id)
        assert stored.program_session_id is None
        assert stored.program_disconnected_at is not None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "get_outcome",
    [
        httpx.Response(500),
        httpx.ReadTimeout("timeout"),
        httpx.ConnectError("mediamtx down"),
        httpx.Response(200, content=b"{not-json"),
        httpx.Response(200, json={"unexpected": True}),
    ],
)
async def test_inconclusive_path_verification_does_not_disconnect_healthy_publisher(
    environment, monkeypatch, get_outcome
):
    client, event, rooms, media, _calls, _start, stop, _csrf = environment
    room = rooms[0]
    _token, auth = await connect_whip(client, event, room, media)
    await ingest.reconcile_once()
    assert (await client.get(admin_url(event, room))).json()["state"] == "processing"
    target_path = auth["path"]
    active_item = dict(media[target_path])
    kicks = []
    recovered = False

    def control(request):
        if "/kick/" in request.url.path:
            kicks.append(request.url.path)
            return httpx.Response(200, json={})
        if "/paths/list" in request.url.path:
            return httpx.Response(200, json={"pageCount": 0, "itemCount": 0, "items": []})
        if "/paths/get/" in request.url.path:
            if recovered:
                return httpx.Response(200, json=active_item)
            if isinstance(get_outcome, Exception):
                raise get_outcome
            return get_outcome
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(control)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        stop.reset_mock()
        await ingest.reconcile_once()
        status = (await client.get(admin_url(event, room))).json()
        assert status["state"] == "degraded"
        assert kicks == []
        stop.assert_not_awaited()
        assert ingest.health[room.id].missing_since is None

        recovered = True
        await ingest.reconcile_once()
        assert (await client.get(admin_url(event, room))).json()["state"] == "processing"
        assert kicks == []
        stop.assert_not_awaited()


@pytest.mark.anyio
async def test_media_paths_final_matching_scan_exceeding_deadline_raises_timeout(environment, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ingest.time, "monotonic", lambda: clock[0])
    step_advances = [0.5, 1.0, 0.5, 1.5]  # Total 3.5s > 3.0s; final matching scan finishes past deadline.
    call_idx = 0

    def handler(request):
        nonlocal call_idx
        page = request.url.params.get("page")
        clock[0] += step_advances[call_idx]
        call_idx += 1
        item_name = "program-test/1/floor" if page == "0" else "program-test/2/floor"
        return httpx.Response(
            200,
            json={"pageCount": 2, "itemCount": 2, "items": [{"name": item_name, "ready": True}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        with pytest.raises(httpx.TimeoutException):
            await ingest.media_paths()

    assert call_idx == 4


@pytest.mark.anyio
async def test_media_paths_enforces_wall_clock_deadline_on_slow_chunked_final_response(environment, monkeypatch):
    monkeypatch.setattr(ingest, "MEDIA_CONTROL_TIMEOUT", 0.06)

    class SlowChunkStream(httpx.AsyncByteStream):
        def __init__(self, payload: bytes):
            self._payload = payload

        async def __aiter__(self):
            mid = len(self._payload) // 2
            await asyncio.sleep(0.04)
            yield self._payload[:mid]
            await asyncio.sleep(0.04)
            yield self._payload[mid:]

    def handler(request):
        payload = b'{"pageCount":1,"itemCount":1,"items":[{"name":"program-test/1/floor","ready":true}]}'
        return httpx.Response(200, stream=SlowChunkStream(payload))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        with pytest.raises(httpx.TimeoutException):
            await ingest.media_paths()


@pytest.mark.anyio
async def test_media_paths_propagates_cancellation_and_preserves_fast_paths(environment, monkeypatch):
    calls = []

    def empty_handler(request):
        calls.append(request.url.params.get("page"))
        return httpx.Response(200, json={"pageCount": 0, "itemCount": 0, "items": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(empty_handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        assert await ingest.media_paths() == {}
    assert calls == ["0"]

    calls.clear()

    def single_page_handler(request):
        calls.append(request.url.params.get("page"))
        return httpx.Response(
            200,
            json={"pageCount": 1, "itemCount": 1, "items": [{"name": "program-test/1/floor", "ready": True}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(single_page_handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        result = await ingest.media_paths()
        assert list(result) == ["program-test/1/floor"]
    assert calls == ["0"]

    started = asyncio.Event()

    class HangingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await asyncio.sleep(10)
            yield b"{}"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, stream=HangingStream()))
    ) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        task = asyncio.create_task(ingest.media_paths())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.anyio
async def test_media_path_enforces_overall_deadline_on_slow_chunked_response(environment, monkeypatch):
    monkeypatch.setattr(ingest, "MEDIA_CONTROL_TIMEOUT", 0.06)

    class SlowChunkStream(httpx.AsyncByteStream):
        def __init__(self, payload: bytes):
            self._payload = payload

        async def __aiter__(self):
            mid = len(self._payload) // 2
            await asyncio.sleep(0.04)
            yield self._payload[:mid]
            await asyncio.sleep(0.04)
            yield self._payload[mid:]

    def handler(_request):
        payload = b'{"name":"program-test/1/floor","ready":true}'
        return httpx.Response(200, stream=SlowChunkStream(payload))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        with pytest.raises(httpx.TimeoutException):
            await ingest.media_path("program-test/1/floor")

    started = asyncio.Event()

    class HangingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await asyncio.sleep(10)
            yield b"{}"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, stream=HangingStream()))
    ) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        task = asyncio.create_task(ingest.media_path("program-test/1/floor"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.anyio
async def test_reconcile_once_per_room_failure_updates_ingest_health_fields(environment, monkeypatch):
    client, event, rooms, media, *_ = environment
    room = rooms[0]
    await connect_whip(client, event, room, media)
    await ingest.reconcile_once()

    connected = (await client.get(admin_url(event, room))).json()
    assert connected["state"] == "processing"
    assert connected["health"]["ingest"]["state"] == "connected"

    def failing_get(request):
        if "/paths/list" in request.url.path:
            return httpx.Response(200, json={"pageCount": 0, "itemCount": 0, "items": []})
        if "/paths/get/" in request.url.path:
            return httpx.Response(500)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_get)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        await ingest.reconcile_once()

    degraded = (await client.get(admin_url(event, room))).json()
    assert degraded["state"] == "degraded"
    assert degraded["health"]["ingest"]["state"] == "degraded"
    assert degraded["health"]["ingest"]["reason"] == "Media control or processing unavailable; retrying automatically."
