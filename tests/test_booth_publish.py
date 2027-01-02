"""Interpreter booth WHIP publishing requires a single-use ticket (#783).

The session a ticket opens is ended by the portal when its interpreter leaves the booth (#1285).
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

from fastapi_app import app
from portal import booth_publish
from portal import program_ingest as ingest
from portal.config import settings
from portal.globals import booths
from portal.roles import INTERPRETER, ROOM_COORDINATOR
from portal.websockets import manager as manager_module
from portal.websockets.manager import (
    ConnectionManager,
    Session,
    _handle_accept_handoff,
    _handle_initiate_handoff,
    _handle_join,
    _handle_leave,
    _handle_request_publish_ticket,
    _handle_set_active,
    _handle_set_broadcast_unlocked,
    broadcast_booth_state,
    manager,
    release_participant,
    schedule_participant_expiry,
)

EVENT = "ticket-test"
ROOM = 7
BOOTH_ID = f"{EVENT}-{ROOM}-en"
PATH = f"{EVENT}/{ROOM}/en"


class MockWebSocket:
    """Captures JSON frames sent by a handler."""

    def __init__(self):
        self.sent = []

    async def send_text(self, data):
        self.sent.append(json.loads(data))


@pytest.fixture
async def booth(monkeypatch):
    """Two interpreters in one booth; Mission Control has broadcast unlocked."""
    monkeypatch.setattr(settings, "mediamtx_auth_hook_secret", "")
    monkeypatch.setattr(settings, "debug", True)
    booth_publish.clear_tickets()
    ingest.failures.clear()
    joined = []
    for name in ("Active", "Backup"):
        participant, _ = await booths.join_participant(
            booth_id=BOOTH_ID,
            display_name=name,
            role="interpreter",
            language="English",
            channel_id=PATH,
            room_id=ROOM,
            connection_id=f"{name}-socket",
        )
        joined.append(participant.participant_id)
    booths.get_booth_sync(BOOTH_ID).broadcast_unlocked = True
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test"
    ) as client:
        yield client, joined
    await booths.remove_booth(EVENT, ROOM, "en")
    booth_publish.clear_tickets()
    ingest.failures.clear()


def session_for(participant_id: str | None, **fields) -> Session:
    """A booth WS session bound to *participant_id*, as after ``booth:join``."""
    return Session(booth_id=BOOTH_ID, participant_id=participant_id, language="English", channel_id=PATH, **fields)


async def request_ticket(participant_id: str | None, **session_overrides) -> dict:
    """Send ``booth:request-publish-ticket`` and return the single reply."""
    ws = MockWebSocket()
    session = session_for(participant_id)
    for key, value in session_overrides.items():
        setattr(session, key, value)
    await _handle_request_publish_ticket(ws, session, {})
    [reply] = ws.sent
    assert reply["type"] == "booth:publish-ticket"
    return reply


def hook_payload(token: str = "", path: str = PATH, **overrides) -> dict:
    """The JSON MediaMTX 1.18 posts to the auth hook for a WHIP publish."""
    return {
        "action": "publish",
        "path": path,
        "protocol": "webrtc",
        "token": token,
        "id": str(uuid4()),
        "ip": "198.51.100.9",
        **overrides,
    }


async def publish(client, **kwargs) -> int:
    """Call the hook and return its status code."""
    return (await client.post("/internal/media-auth", json=hook_payload(**kwargs))).status_code


@pytest.mark.anyio
async def test_anonymous_booth_publish_is_rejected(booth):
    """Without a ticket MediaMTX is told to refuse the publisher."""
    client, _ = booth
    assert await publish(client) == 401
    assert await publish(client, token="guessed-ticket") == 401


@pytest.mark.anyio
async def test_active_interpreter_ticket_publishes_once(booth):
    """The active interpreter's ticket is accepted exactly once."""
    client, (active, _) = booth
    reply = await request_ticket(active)
    assert reply["expires_in"] == int(booth_publish.TICKET_TTL_SECS)

    assert await publish(client, token=reply["ticket"]) == 204
    # Replaying the same ticket (e.g. an attacker who sniffed it) is refused.
    assert await publish(client, token=reply["ticket"]) == 401


@pytest.mark.anyio
async def test_active_interpreter_ticket_is_single_use_under_concurrency(booth):
    """Concurrent WHIP attempts with one ticket create only the winning publisher record."""
    client, (active, _) = booth
    reply = await request_ticket(active)
    session_ids = (str(uuid4()), str(uuid4()))

    statuses = await asyncio.gather(
        *(publish(client, token=reply["ticket"], id=session_id) for session_id in session_ids)
    )

    assert sorted(statuses) == [204, 401]
    [winner_id] = [session_id for session_id, status in zip(session_ids, statuses, strict=True) if status == 204]
    assert booths.get_booth_sync(BOOTH_ID).active_interpreter_id == active
    publishers = booth_publish._publishers.get(BOOTH_ID, {})
    assert set(publishers) == {winner_id}


@pytest.mark.anyio
async def test_backup_interpreter_and_unjoined_socket_get_no_ticket(booth):
    """Only the active interpreter can obtain a ticket."""
    _, (_, backup) = booth
    assert "ticket" not in await request_ticket(backup)
    assert (await request_ticket(None))["error"] == "Join the booth before going live."


@pytest.mark.anyio
async def test_ticket_is_bound_to_server_path_not_client_channel(booth):
    """The ticket path comes from booth_id, never from the client's channel_id."""
    client, (active, _) = booth
    # A client-supplied channel_id at join must not redirect the ticket.
    reply = await request_ticket(active, channel_id="other-event/1/en")
    assert await publish(client, token=reply["ticket"], path="other-event/1/en") == 401
    # The mismatched attempt spent the ticket.
    assert await publish(client, token=reply["ticket"]) == 401


@pytest.mark.anyio
async def test_handoff_revokes_an_unused_ticket(booth):
    """A handoff before the WHIP offer arrives makes the old ticket useless."""
    client, (active, backup) = booth
    reply = await request_ticket(active)
    await booths.set_active_interpreter(BOOTH_ID, active, backup, "English", PATH)
    assert await publish(client, token=reply["ticket"]) == 401


@pytest.mark.anyio
async def test_expired_ticket_is_rejected(booth, monkeypatch):
    """Tickets stop working after TICKET_TTL_SECS."""
    client, (active, _) = booth
    reply = await request_ticket(active)
    clock = booth_publish.time.monotonic() + booth_publish.TICKET_TTL_SECS + 1
    monkeypatch.setattr(booth_publish.time, "monotonic", lambda: clock)
    assert await publish(client, token=reply["ticket"]) == 401


@pytest.mark.anyio
async def test_booth_paths_refuse_non_webrtc_publishers(booth):
    """Booth paths are browser WHIP only; RTSP is refused even with a ticket."""
    client, (active, _) = booth
    reply = await request_ticket(active)
    assert await publish(client, token=reply["ticket"], protocol="rtsp", ip="172.18.0.2") == 401


@pytest.mark.anyio
async def test_failed_booth_publishes_are_throttled(booth):
    """Booth failures share the floor's per-IP throttle."""
    client, _ = booth
    for _ in range(10):
        assert await publish(client) == 401
    assert await publish(client) == 429


def test_ticket_store_is_bounded(monkeypatch):
    """The in-memory store evicts the oldest tickets beyond MAX_TICKETS."""
    booth_publish.clear_tickets()
    monkeypatch.setattr(booth_publish, "MAX_TICKETS", 3)
    secrets = [booth_publish.issue_ticket(BOOTH_ID, "p", PATH) for _ in range(5)]
    assert len(booth_publish._tickets) == 3
    assert booth_publish.redeem_ticket(secrets[0], PATH) is None
    assert booth_publish.redeem_ticket(secrets[-1], PATH) is not None
    booth_publish.clear_tickets()


@pytest.mark.anyio
async def test_locked_broadcast_issues_no_ticket(booth):
    """Mission Control's Stop is enforced by the server, not only by the browser."""
    _, (active, _) = booth
    booths.get_booth_sync(BOOTH_ID).broadcast_unlocked = False
    assert (await request_ticket(active))["error"] == "Broadcast is stopped by Mission Control."


@pytest.mark.anyio
async def test_lock_after_issue_revokes_the_ticket(booth):
    """A Stop between issuing and redeeming the ticket refuses the publish."""
    client, (active, _) = booth
    reply = await request_ticket(active)
    await booths.set_broadcast_unlocked(BOOTH_ID, False, "English", PATH)
    assert await publish(client, token=reply["ticket"]) == 401


@pytest.mark.anyio
async def test_join_cannot_take_over_another_participants_id(booth):
    """Naming the active interpreter's ID at join yields a fresh ID, not their record or tickets."""
    _, (active, _) = booth
    ws = MockWebSocket()
    intruder = Session(
        booth_id=BOOTH_ID, participant_id=None, language="English", channel_id=PATH, granted_role="interpreter"
    )
    await _handle_join(ws, intruder, {"role": "interpreter", "display_name": "Intruder", "participant_id": active})
    joined = next(m for m in ws.sent if m["type"] == "booth:joined")
    assert joined["participant_id"] != active
    assert intruder.participant_id == joined["participant_id"]
    assert booths.get_booth_sync(BOOTH_ID).participants[active].display_name == "Active"
    assert "ticket" not in await request_ticket(intruder.participant_id)


@pytest.mark.anyio
async def test_socket_can_rejoin_with_its_own_id(booth):
    """A socket re-sending booth:join keeps the ID it already holds."""
    _, (active, _) = booth
    ws = MockWebSocket()
    own = Session(
        booth_id=BOOTH_ID, participant_id=active, language="English", channel_id=PATH, granted_role="interpreter"
    )
    await _handle_join(ws, own, {"role": "interpreter", "display_name": "Active", "participant_id": active})
    assert next(m for m in ws.sent if m["type"] == "booth:joined")["participant_id"] == active


@pytest.mark.anyio
async def test_reconnected_socket_rejoins_with_its_previous_id(booth):
    """After its socket drops, an interpreter's new socket gets its ID back (the booth page relies on this)."""
    _, (active, backup) = booth
    await booths.leave_participant(BOOTH_ID, active, "English", PATH)
    assert booths.get_booth_sync(BOOTH_ID).active_interpreter_id == backup

    ws = MockWebSocket()
    reconnected = Session(
        booth_id=BOOTH_ID, participant_id=None, language="English", channel_id=PATH, granted_role="interpreter"
    )
    await _handle_join(ws, reconnected, {"role": "interpreter", "display_name": "Active", "participant_id": active})
    joined = next(m for m in ws.sent if m["type"] == "booth:joined")
    assert joined["participant_id"] == active
    # The backup took over while the socket was down; rejoining does not take the booth back.
    assert joined["state"]["active_interpreter_id"] == backup
    assert "ticket" not in await request_ticket(active)


async def restart_portal(active: str) -> None:
    """Forget the booth as a portal restart does, keeping only its saved live record."""
    booths.get_booth_sync(BOOTH_ID).participants[active].joined_by = "user:1"
    record = booths.get_booth_sync(BOOTH_ID).live_record()
    await booths.remove_booth(EVENT, ROOM, "en")
    await booths.restore([record])


@pytest.mark.anyio
async def test_restored_interpreter_still_needs_a_fresh_single_use_ticket(booth):
    """Getting the active slot back after a restart does not let anyone publish without a ticket (#783)."""
    client, (active, _) = booth
    await restart_portal(active)
    ws = MockWebSocket()
    returning = Session(
        booth_id=BOOTH_ID,
        participant_id=None,
        language="English",
        channel_id=PATH,
        granted_role="interpreter",
        session_key="user:1",
    )
    await _handle_join(ws, returning, {"role": "interpreter", "display_name": "Active"})
    joined = next(m for m in ws.sent if m["type"] == "booth:joined")
    assert joined["participant_id"] == active
    assert joined["state"]["active_interpreter_id"] == active

    assert await publish(client) == 401
    reply = await request_ticket(active)
    assert await publish(client, token=reply["ticket"]) == 204
    assert await publish(client, token=reply["ticket"]) == 401


@pytest.mark.anyio
async def test_restored_slot_needs_a_granted_role_and_the_same_session(booth):
    """The saved identity says who was active, not what a session may do."""
    _, (active, _) = booth
    await restart_portal(active)
    ws = MockWebSocket()
    no_role = Session(
        booth_id=BOOTH_ID,
        participant_id=None,
        language="English",
        channel_id=PATH,
        granted_role=None,
        session_key="user:1",
    )
    await _handle_join(ws, no_role, {"role": "interpreter", "display_name": "Active"})
    assert ws.sent == [
        {"type": "booth:error", "request_type": "booth:join", "message": "No role assigned for this session."}
    ]

    stranger = Session(
        booth_id=BOOTH_ID,
        participant_id=None,
        language="English",
        channel_id=PATH,
        granted_role="interpreter",
        session_key="user:2",
    )
    await _handle_join(ws, stranger, {"role": "interpreter", "display_name": "Active", "participant_id": active})
    joined = ws.sent[-1]
    assert joined["participant_id"] != active
    assert joined["state"]["active_interpreter_id"] == active
    assert "ticket" not in await request_ticket(joined["participant_id"])
    assert booths.get_booth_sync(BOOTH_ID).participants[active].connected is False


# ── Ending the WHIP session when its interpreter leaves (#1285) ──────────────


@pytest.fixture
async def media(booth, monkeypatch):
    """The booth with a fake MediaMTX control API: ``paths`` it serves and ``kicks`` it received."""
    paths: dict[str, dict] = {}
    kicks: list[str] = []
    failure: list[Exception] = []

    def control(request: httpx.Request) -> httpx.Response:
        if failure:
            raise failure[0]
        url = request.url.path
        if "/paths/get/" in url:
            name = url.split("/paths/get/")[1]
            return httpx.Response(200, json=paths[name]) if name in paths else httpx.Response(404)
        session_id = url.rsplit("/", 1)[-1]
        assert request.method == "POST" and url == f"/v3/webrtcsessions/kick/{session_id}"
        kicks.append(session_id)
        live = paths.get(PATH)
        if not live or live["source"]["id"] != session_id:
            return httpx.Response(404)
        del paths[PATH]
        return httpx.Response(200, json={})

    async def broadcast(_booth_id, _state):
        return None

    monkeypatch.setattr(manager_module, "broadcast_booth_state", broadcast)
    async with httpx.AsyncClient(transport=httpx.MockTransport(control)) as media_client:
        monkeypatch.setattr(ingest, "get_http_client", lambda: media_client)
        yield *booth, paths, kicks, failure


async def go_live(client, participant_id: str, paths: dict) -> str:
    """Publish as *participant_id* and return the MediaMTX session it opened."""
    session_id = str(uuid4())
    reply = await request_ticket(participant_id)
    assert await publish(client, token=reply["ticket"], id=session_id) == 204
    paths[PATH] = {"name": PATH, "ready": True, "source": {"type": "webRTCSession", "id": session_id}}
    return session_id


async def failed_offers(client, participant_id: str, count: int) -> None:
    """Authorize offers that never finish negotiating or replace the live source."""
    for _ in range(count):
        reply = await request_ticket(participant_id)
        assert await publish(client, token=reply["ticket"]) == 204


def participant_ids() -> list[str]:
    return list(booths.get_booth_sync(BOOTH_ID).participants)


def socket_session(participant_id: str) -> Session:
    """The session of the socket that currently holds *participant_id*."""
    record = booths.get_booth_sync(BOOTH_ID).participants[participant_id]
    return session_for(participant_id, connection_id=record.connection_id)


@pytest.mark.anyio
async def test_revoked_live_interpreter_has_their_session_kicked(media):
    """Closing a revoked socket ends the audio it was sending, without the browser's help."""
    client, (active, backup), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)

    await release_participant(socket_session(active), immediate=True)

    # The backup is promoted but is not live: the kicked session is the revoked interpreter's.
    assert booths.get_booth_sync(BOOTH_ID).active_interpreter_id == backup
    assert kicks == [session_id]
    assert PATH not in paths


@pytest.mark.anyio
@pytest.mark.parametrize("identity", ["invite", "user"])
async def test_revoking_access_kicks_a_publisher_whose_socket_had_dropped(media, identity):
    """Invite revocation and membership removal reach an interpreter kept for the reconnect grace."""
    client, _, paths, kicks, _ = media
    for participant_id in participant_ids():
        await booths.leave_participant(BOOTH_ID, participant_id, "English", PATH)
    who = {"invite_public_id": "inv-live"} if identity == "invite" else {"user_id": 71}
    live, _ = await booths.join_participant(
        BOOTH_ID, "Live", "interpreter", "English", PATH, room_id=ROOM, connection_id="live-socket", **who
    )
    session_id = await go_live(client, live.participant_id, paths)
    await booths.disconnect_participant(BOOTH_ID, live.participant_id, "live-socket")
    assert kicks == []

    if identity == "invite":
        await manager.close_token_sessions("inv-live", booth_id=BOOTH_ID)
    else:
        await manager.close_user_sessions(71, booth_id=BOOTH_ID)

    assert participant_ids() == []
    assert kicks == [session_id]


@pytest.mark.anyio
async def test_newer_publisher_survives_the_previous_one_being_revoked(media):
    """After a handoff the path belongs to the new interpreter; only the old session id is kicked."""
    client, (active, backup), paths, kicks, _ = media
    older = await go_live(client, active, paths)
    await booths.set_active_interpreter(BOOTH_ID, active, backup, "English", PATH)
    newer = await go_live(client, backup, paths)

    await release_participant(socket_session(active), immediate=True)

    assert active not in participant_ids()
    assert kicks == [older]
    assert paths[PATH]["source"]["id"] == newer


@pytest.mark.anyio
async def test_retry_that_failed_does_not_hide_the_live_session(media):
    """A second authorized publish that never went live still leaves the first one kickable."""
    client, (active, _), paths, kicks, _ = media
    live = await go_live(client, active, paths)
    reply = await request_ticket(active)
    assert await publish(client, token=reply["ticket"], id=str(uuid4())) == 204

    await release_participant(socket_session(active), immediate=True)

    assert live in kicks
    assert PATH not in paths


@pytest.mark.anyio
async def test_dropped_socket_keeps_its_audio_until_the_grace_runs_out(media, monkeypatch):
    """A socket that merely drops keeps publishing; only running out of grace ends the session."""
    client, (active, _), paths, kicks, _ = media
    monkeypatch.setattr(settings, "booth_reconnect_grace_seconds", 30.0)
    scheduled = []
    monkeypatch.setattr(manager_module, "schedule_participant_expiry", lambda *args: scheduled.append(args))
    session_id = await go_live(client, active, paths)

    await release_participant(socket_session(active), immediate=False)

    assert active in participant_ids()
    assert kicks == []
    assert scheduled == [(BOOTH_ID, active, "Active-socket", 30.0)]

    expiries = []
    monkeypatch.setattr(manager_module, "track_task", expiries.append)
    schedule_participant_expiry(BOOTH_ID, active, "Active-socket", 0)
    await asyncio.wait_for(expiries[0], timeout=10)
    assert active not in participant_ids()
    assert kicks == [session_id]


@pytest.mark.anyio
async def test_leaving_the_booth_ends_the_session(media):
    """An interpreter who leaves is no longer in the booth, so their audio stops with them."""
    client, (active, _), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)
    await _handle_leave(socket_session(active))
    assert kicks == [session_id]


@pytest.mark.anyio
@pytest.mark.parametrize("recorded", [True, False])
async def test_stop_kicks_the_booth_path_source(media, recorded):
    """Mission Control's Stop ends the path's publisher, recorded or not (e.g. after a portal restart)."""
    client, (active, _), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)
    if not recorded:
        booth_publish._publishers.clear()

    ws = MockWebSocket()
    await _handle_set_broadcast_unlocked(ws, session_for(None, granted_role="room_coordinator"), {"unlocked": False})

    assert ws.sent == []
    assert booths.get_booth_sync(BOOTH_ID).broadcast_unlocked is False
    assert kicks == [session_id]
    assert PATH not in paths


@pytest.mark.anyio
async def test_deleting_a_booth_kicks_its_path_source(media):
    """Closing a deleted booth's sessions ends its publisher even with no socket left to close."""
    client, (active, _), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)
    await manager.close_booth_sessions(BOOTH_ID)
    assert kicks == [session_id]


@pytest.mark.anyio
async def test_session_that_already_ended_counts_as_kicked(media, caplog):
    """MediaMTX answering 404 for a session that is gone is not an error."""
    client, (active, _), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)
    del paths[PATH]

    with caplog.at_level("WARNING", logger="portal.booth_publish"):
        await release_participant(socket_session(active), immediate=True)

    assert kicks == [session_id]
    assert caplog.records == []


@pytest.mark.anyio
async def test_unreachable_mediamtx_does_not_block_revocation_or_stop(media, caplog):
    """The kick is best effort: the booth still changes, and the log names no session."""
    client, (active, backup), paths, kicks, failure = media
    session_id = await go_live(client, active, paths)
    failure.append(httpx.ConnectError("media down"))

    with caplog.at_level("WARNING", logger="portal.booth_publish"):
        await release_participant(socket_session(active), immediate=True)
        ws = MockWebSocket()
        await _handle_set_broadcast_unlocked(
            ws, session_for(None, granted_role="room_coordinator"), {"unlocked": False}
        )

    assert participant_ids() == [backup]
    assert booths.get_booth_sync(BOOTH_ID).broadcast_unlocked is False
    assert ws.sent == []
    assert kicks == []
    assert caplog.records and all(r.levelname == "WARNING" for r in caplog.records)
    assert session_id not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("session_id", ["", "not-a-uuid"])
async def test_hook_without_a_session_id_is_refused(booth, session_id):
    """A publish the portal could not end later is never allowed."""
    client, (active, _) = booth
    reply = await request_ticket(active)
    assert await publish(client, token=reply["ticket"], id=session_id) == 401
    assert booth_publish._publishers == {}


@pytest.mark.anyio
async def test_failed_kick_is_retried_by_stop(media):
    """A kick that failed while MediaMTX was down is kept, so a later Stop still ends that session."""
    client, (active, _), paths, kicks, failure = media
    session_id = await go_live(client, active, paths)
    failure.append(httpx.ConnectError("media down"))
    await release_participant(socket_session(active), immediate=True)
    failure.clear()

    ws = MockWebSocket()
    await _handle_set_broadcast_unlocked(ws, session_for(None, granted_role="room_coordinator"), {"unlocked": False})

    assert kicks == [session_id]
    assert PATH not in paths


@pytest.mark.anyio
async def test_stop_does_not_kick_a_publisher_that_started_after_unlock(media, monkeypatch):
    """A Stop still talking to MediaMTX when the booth is unlocked again leaves the new source alone."""
    client, (active, _), paths, kicks, _ = media
    newer = str(uuid4())
    real_end = booth_publish.end_publishers

    async def unlock_meanwhile(publishers, **kwargs):
        await real_end(publishers, **kwargs)
        booths.get_booth_sync(BOOTH_ID).broadcast_unlocked = True
        paths[PATH] = {"name": PATH, "ready": True, "source": {"type": "webRTCSession", "id": newer}}

    monkeypatch.setattr(booth_publish, "end_publishers", unlock_meanwhile)
    ws = MockWebSocket()
    await _handle_set_broadcast_unlocked(ws, session_for(None, granted_role="room_coordinator"), {"unlocked": False})

    assert kicks == []
    assert paths[PATH]["source"]["id"] == newer


@pytest.mark.anyio
async def test_stalled_broadcast_does_not_hold_up_the_kick(media, monkeypatch):
    """The session is ended before the booth state is broadcast, so a stuck recipient cannot delay it."""
    client, (active, _), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)
    stuck = asyncio.Event()

    async def stalled(_booth_id, _state):
        await stuck.wait()

    monkeypatch.setattr(manager_module, "broadcast_booth_state", stalled)
    release = asyncio.create_task(release_participant(socket_session(active), immediate=True))
    for _ in range(500):
        if kicks:
            break
        await asyncio.sleep(0.01)
    assert kicks == [session_id]
    assert not release.done()
    stuck.set()
    await release


@pytest.mark.anyio
async def test_live_session_evicted_by_failed_retries_is_still_ended(media, monkeypatch):
    """Retries that fill the per-booth cap cannot leave the live session out of reach."""
    client, (active, _), paths, kicks, _ = media
    monkeypatch.setattr(booth_publish, "MAX_SESSIONS_PER_BOOTH", 2)
    live = await go_live(client, active, paths)
    await failed_offers(client, active, 3)
    assert live not in booth_publish._publishers[BOOTH_ID]

    await release_participant(socket_session(active), immediate=True)

    assert kicks[-1] == live
    assert PATH not in paths


@pytest.mark.anyio
async def test_revocation_ends_unknown_source_even_when_backup_retries(media, monkeypatch):
    """Even if both interpreters lose session IDs, revocation must end an unknown source."""
    client, (active, backup), paths, kicks, _ = media
    monkeypatch.setattr(booth_publish, "MAX_SESSIONS_PER_BOOTH", 1)
    await failed_offers(client, active, 1)
    live = await go_live(client, active, paths)
    await failed_offers(client, active, 1)
    media_path = ingest.media_path

    async def backup_retries(path):
        monkeypatch.setattr(ingest, "media_path", media_path)
        await failed_offers(client, backup, 3)
        return await media_path(path)

    monkeypatch.setattr(ingest, "media_path", backup_retries)
    await release_participant(socket_session(active), immediate=True)

    assert kicks[-1] == live
    assert PATH not in paths


@pytest.mark.anyio
async def test_stop_spares_an_evicted_session_that_started_after_unlock(media, monkeypatch):
    """A new session pushed out of the records while Stop's kick is pending is not treated as unowned."""
    client, (active, _), paths, kicks, _ = media
    monkeypatch.setattr(booth_publish, "MAX_SESSIONS_PER_BOOTH", 1)
    old = await go_live(client, active, paths)
    newer = str(uuid4())
    real_kick = booth_publish._kick_session

    async def unlock_meanwhile(path, source_type, session_id):
        await real_kick(path, source_type, session_id)
        if session_id == old:
            booths.get_booth_sync(BOOTH_ID).broadcast_unlocked = True
            paths[PATH] = {"name": PATH, "ready": True, "source": {"type": "webRTCSession", "id": newer}}

    monkeypatch.setattr(booth_publish, "_kick_session", unlock_meanwhile)
    ws = MockWebSocket()
    await _handle_set_broadcast_unlocked(ws, session_for(None, granted_role="room_coordinator"), {"unlocked": False})

    assert kicks == [old]
    assert paths[PATH]["source"]["id"] == newer


@pytest.mark.anyio
async def test_removing_booths_is_refused_whole_when_one_is_live():
    """A room update that drops a live booth removes none of the requested booths."""
    from portal.booth_state import BoothRegistry

    registry = BoothRegistry()
    for code in ("de", "fr"):
        await registry.set_broadcast_unlocked(f"{EVENT}-{ROOM}-{code}", True, code, f"{EVENT}/{ROOM}/{code}")
    registry.get_booth_sync(f"{EVENT}-{ROOM}-fr").ingest_status = "connected"

    assert await registry.remove_idle_booths(EVENT, ROOM, ["de", "fr"]) == "fr"
    assert registry.get_booth_sync(f"{EVENT}-{ROOM}-de") is not None

    registry.get_booth_sync(f"{EVENT}-{ROOM}-fr").ingest_status = "disconnected"
    assert await registry.remove_idle_booths(EVENT, ROOM, ["de", "fr"]) is None
    assert registry.get_booth_sync(f"{EVENT}-{ROOM}-de") is None
    assert registry.get_booth_sync(f"{EVENT}-{ROOM}-fr") is None


@pytest.mark.anyio
async def test_deleting_a_booth_refuses_a_ticket_issued_during_reconnect_grace(media):
    """A participant kept for the reconnect grace cannot start a new session once the booth is deleted."""
    client, (active, _), _, _, _ = media
    reply = await request_ticket(active)
    await booths.disconnect_participant(BOOTH_ID, active, "Active-socket")
    assert active in participant_ids()

    await manager.close_booth_sessions(BOOTH_ID)

    assert active in participant_ids()  # the grace itself is unchanged
    assert await publish(client, token=reply["ticket"], id=str(uuid4())) == 401


# ── Choosing who is live ends the outgoing audio (#1338) ─────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize("from_mission_control", [True, False])
async def test_making_someone_else_live_ends_the_outgoing_session(media, from_mission_control):
    """The interpreter taken off air stops sending, even while their socket is down."""
    client, (active, backup), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)
    # Their booth socket dropped: they would not hear the change until the grace ran out.
    await booths.disconnect_participant(BOOTH_ID, active, "Active-socket")
    if from_mission_control:
        requester = session_for(None, granted_role=ROOM_COORDINATOR)
    else:
        await booths.join_participant(
            BOOTH_ID, "Coordinator", ROOM_COORDINATOR, "English", PATH, room_id=ROOM, connection_id="coord-socket"
        )
        coordinator = next(
            p for p, r in booths.get_booth_sync(BOOTH_ID).participants.items() if r.role == ROOM_COORDINATOR
        )
        requester = session_for(coordinator, granted_role=ROOM_COORDINATOR)
    ws = MockWebSocket()
    manager.add(ws, requester)
    try:
        await _handle_set_active(ws, requester, {"type": "booth:set-active", "target_id": backup})
    finally:
        manager.remove(ws)

    assert ws.sent[-1]["state"]["active_interpreter_id"] == backup
    assert kicks == [session_id]
    assert PATH not in paths


@pytest.mark.anyio
async def test_the_new_live_interpreters_session_is_kept(media):
    """Only sessions of interpreters who are no longer live are ended."""
    client, (active, backup), paths, kicks, _ = media
    older = await go_live(client, active, paths)
    requester = session_for(None, granted_role=ROOM_COORDINATOR)
    await _handle_set_active(MockWebSocket(), requester, {"type": "booth:set-active", "target_id": backup})
    newer = await go_live(client, backup, paths)

    # Choosing the interpreter who is already live changes nothing.
    await _handle_set_active(MockWebSocket(), requester, {"type": "booth:set-active", "target_id": backup})

    assert kicks == [older]
    assert paths[PATH]["source"]["id"] == newer


@pytest.mark.anyio
@pytest.mark.parametrize("reselect", [False, True])
async def test_assignment_spares_a_new_live_session_evicted_during_the_kick(media, monkeypatch, reselect):
    """A delayed Mission Control assignment can outlive another selection and fresh WHIP offers."""
    client, (active, backup), paths, kicks, _ = media
    monkeypatch.setattr(booth_publish, "MAX_SESSIONS_PER_BOOTH", 1)
    older = await go_live(client, active, paths)
    current = active if reselect else backup
    newer = None
    real_kick = booth_publish._kick_session

    async def publish_during_kick(*args):
        nonlocal newer
        monkeypatch.setattr(booth_publish, "_kick_session", real_kick)
        if reselect:
            await _handle_set_active(
                MockWebSocket(), session_for(None, granted_role=ROOM_COORDINATOR), {"target_id": active}
            )
        newer = await go_live(client, current, paths)
        await failed_offers(client, current, 1)
        await real_kick(*args)

    monkeypatch.setattr(booth_publish, "_kick_session", publish_during_kick)
    ws = MockWebSocket()
    requester = session_for(None, granted_role=ROOM_COORDINATOR)
    manager.add(ws, requester)
    try:
        await _handle_set_active(ws, requester, {"target_id": backup})
    finally:
        manager.remove(ws)

    assert ws.sent[-1]["state"]["active_interpreter_id"] == current
    assert kicks == [older]
    assert paths[PATH]["source"]["id"] == newer


@pytest.mark.anyio
@pytest.mark.parametrize("wait_for", ["kick", "membership", "send", "reply"])
async def test_late_assignment_cannot_overwrite_newer_selection(media, monkeypatch, wait_for):
    """The first switch to Backup must not arrive after Mission Control selected Active again."""
    client, (active, backup), paths, _, _ = media
    await go_live(client, active, paths)
    room = ConnectionManager()
    monkeypatch.setattr(manager_module, "manager", room)
    observer = MockWebSocket()
    recipient = session_for(backup, granted_role=INTERPRETER, user_id=7)
    room.add(observer, recipient)
    requester = MockWebSocket()
    coordinator = session_for(None, granted_role=ROOM_COORDINATOR)
    room.add(requester, coordinator)
    started = asyncio.Event()
    resume = asyncio.Event()

    def pause_once(call):
        async def delayed(*args):
            if not started.is_set():
                started.set()
                await resume.wait()
            return await call(*args)

        return delayed

    async def membership(_booth_id, users):
        return users

    if wait_for in {"kick", "reply"}:
        if wait_for == "kick":
            monkeypatch.setattr(booth_publish, "_kick_session", pause_once(booth_publish._kick_session))
        else:
            # The booth heard the first selection, but the direct reply still awaits listener delivery.
            listeners = manager_module.listener_manager
            monkeypatch.setattr(listeners, "broadcast_booth_state", pause_once(listeners.broadcast_booth_state))
        first = _handle_set_active(requester, coordinator, {"target_id": backup})
    else:
        await _handle_initiate_handoff(MockWebSocket(), socket_session(active), {})
        if wait_for == "send":
            monkeypatch.setattr(observer, "send_text", pause_once(observer.send_text))
        else:
            room.set_membership_checker(pause_once(membership))
        first = _handle_accept_handoff(observer, recipient, {})
    monkeypatch.setattr(manager_module, "broadcast_booth_state", broadcast_booth_state)
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        tasks.create_task(first)
        await started.wait()
        second = tasks.create_task(
            _handle_set_active(
                MockWebSocket(),
                session_for(None, granted_role=ROOM_COORDINATOR),
                {"target_id": active, "expected_active_id": backup},
            )
        )
        if wait_for == "send":
            await asyncio.sleep(0)  # The new state must queue behind the in-flight send.
        else:
            await second  # Neither MediaMTX nor membership I/O should hold up another assignment.
        assert booths.get_booth_sync(BOOTH_ID).active_interpreter_id == active
        resume.set()

    latest = await booths.get_booth(BOOTH_ID)
    assert observer.sent[-1]["state"] == latest
    assert requester.sent[-1]["state"] == latest
    if wait_for in {"kick", "reply"}:
        assert len(requester.sent) > len(observer.sent)  # The first coordinator also got its direct reply.


@pytest.mark.anyio
@pytest.mark.parametrize("invalidate", ["remove", "revoke_session", "delete"])
async def test_assignment_withholds_state_after_access_or_booth_disappears(booth, monkeypatch, invalidate):
    _, (_, backup) = booth
    room = ConnectionManager()
    monkeypatch.setattr(manager_module, "manager", room)
    ws = MockWebSocket()
    coordinator = session_for(None, granted_role=ROOM_COORDINATOR, user_id=7)
    room.add(ws, coordinator)
    listeners = manager_module.ListenerConnectionManager()
    monkeypatch.setattr(manager_module, "listener_manager", listeners)
    listener = MockWebSocket()
    listeners.add(listener, BOOTH_ID)

    async def check_membership(_booth_id, users):
        if invalidate == "delete":
            await booths.remove_booth(EVENT, ROOM, "en")
        else:
            getattr(room, invalidate)(ws)
        return users

    room.set_membership_checker(check_membership)
    await _handle_set_active(ws, coordinator, {"target_id": backup})
    assert ws.sent == []
    if invalidate == "delete":
        assert booths.get_booth_sync(BOOTH_ID) is None
        assert listener.sent == []


@pytest.mark.anyio
async def test_listener_waiting_for_earlier_send_drops_deleted_booth_state(booth):
    listeners = manager_module.ListenerConnectionManager()
    listener = MockWebSocket()
    listeners.add(listener, BOOTH_ID)
    state = await booths.get_booth(BOOTH_ID)
    async with listeners._state_lock(BOOTH_ID):
        pending = asyncio.create_task(listeners.broadcast_booth_state(BOOTH_ID, state))
        await asyncio.sleep(0)
        await booths.remove_booth(EVENT, ROOM, "en")
    await pending
    assert listener.sent == []


@pytest.mark.anyio
async def test_late_assignment_and_leave_do_not_recreate_a_deleted_booth(booth):
    _, (active, backup) = booth
    session = socket_session(active)
    await booths.remove_booth(EVENT, ROOM, "en")
    await _handle_set_active(MockWebSocket(), session, {"target_id": backup})
    await _handle_accept_handoff(MockWebSocket(), session, {})
    await _handle_leave(session)
    assert session.participant_id is None
    assert booths.get_booth_sync(BOOTH_ID) is None


@pytest.mark.anyio
@pytest.mark.parametrize("direction", ["offered", "requested"])
@pytest.mark.parametrize("after_retry", [False, True])
async def test_accepting_handoff_ends_the_outgoing_session(media, monkeypatch, direction, after_retry):
    """Whether the mic was offered or requested, only the outgoing interpreter loses their session."""
    client, (active, backup), paths, kicks, _ = media
    if after_retry:
        # The source lookup must leave a recorded live ID for the normal kick, exactly once.
        monkeypatch.setattr(booth_publish, "MAX_SESSIONS_PER_BOOTH", 1)
        await failed_offers(client, active, 2)
    session_id = await go_live(client, active, paths)
    initiator, acceptor = (active, backup) if direction == "offered" else (backup, active)

    await _handle_initiate_handoff(MockWebSocket(), socket_session(initiator), {})
    await _handle_accept_handoff(MockWebSocket(), socket_session(acceptor), {"type": "booth:accept-handoff"})

    assert booths.get_booth_sync(BOOTH_ID).active_interpreter_id == backup
    assert kicks == [session_id]
    assert PATH not in paths


@asynccontextmanager
async def handoff_during_kick(media, monkeypatch, *, requested: bool = False):
    """Pause the first MediaMTX kick after acceptance, then finish it against the mock control API."""
    client, (active, backup), paths, _, _ = media
    await go_live(client, active, paths)
    await booths.update_participant_state(BOOTH_ID, active, "English", PATH, mic_active=True, ingest_connected=True)
    initiator, acceptor = (backup, active) if requested else (active, backup)
    await _handle_initiate_handoff(MockWebSocket(), socket_session(initiator), {})

    broadcasts: list[dict] = []
    kick_started = asyncio.Event()
    allow_kick_finish = asyncio.Event()
    real_kick = booth_publish._kick_session

    async def slow_kick(path, source_type, session_id):
        if not kick_started.is_set():
            kick_started.set()
            await allow_kick_finish.wait()
        await real_kick(path, source_type, session_id)

    async def capture_broadcast(_booth_id, state):
        broadcasts.append(state)

    monkeypatch.setattr(booth_publish, "_kick_session", slow_kick)
    monkeypatch.setattr(manager_module, "broadcast_booth_state", capture_broadcast)

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        tasks.create_task(_handle_accept_handoff(MockWebSocket(), socket_session(acceptor), {}))
        await kick_started.wait()
        try:
            yield broadcasts
        finally:
            allow_kick_finish.set()


@pytest.mark.anyio
async def test_handoff_survives_outgoing_socket_loss_after_acceptance(media, monkeypatch):
    """The outgoing tab misses the change. Its audio still ends and the booth gets fresh state."""
    _, (active, _), paths, kicks, _ = media
    async with handoff_during_kick(media, monkeypatch) as broadcasts:
        older = paths[PATH]["source"]["id"]
        await booths.disconnect_participant(BOOTH_ID, active, "Active-socket")

    assert kicks == [older]
    assert PATH not in paths
    assert not booths.get_booth_sync(BOOTH_ID).participants[active].connected
    assert broadcasts == [await booths.get_booth(BOOTH_ID)]


@pytest.mark.anyio
@pytest.mark.parametrize("evict_new_session", [False, True])
async def test_handoff_kick_spares_a_new_incoming_session(media, monkeypatch, evict_new_session):
    """While the outgoing socket handles acceptance, the requester can already get a ticket."""
    client, (_, backup), paths, kicks, _ = media
    async with handoff_during_kick(media, monkeypatch, requested=True):
        older = paths[PATH]["source"]["id"]
        newer = await go_live(client, backup, paths)
        if evict_new_session:
            # Authorizations whose negotiation never finishes can crowd out the live session.
            await failed_offers(client, backup, booth_publish.MAX_SESSIONS_PER_BOOTH)
            assert newer not in booth_publish._publishers[BOOTH_ID]

    assert kicks == [older]
    assert paths[PATH]["source"]["id"] == newer


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("pause_at", "early_failures", "incoming_live", "attempts"),
    [
        ("kick", 0, False, 3),
        ("kick", 2, False, 5),  # The first lookup identifies the source before both sides lose IDs.
        ("lookup", 0, False, 2),
        ("lookup", 0, False, 3),
        ("lookup", 0, False, 5),  # A known outgoing ID still ends if incoming history is incomplete.
        ("lookup", 0, True, 2),
        ("lookup", 2, False, 3),  # Only the outgoing side has lost track of its middle ID.
        ("lookup", 2, True, 2),  # Both sides have lost IDs. Spare the new live source.
        ("lookup-error", 0, False, 3),
    ],
)
async def test_handoff_handles_retries_by_both_interpreters(
    media, monkeypatch, pause_at, early_failures, incoming_live, attempts
):
    """The incoming interpreter's failed offers can fill the store while the old audio is still live."""
    client, (active, backup), paths, kicks, _ = media
    monkeypatch.setattr(booth_publish, "MAX_SESSIONS_PER_BOOTH", 2)

    await failed_offers(client, active, early_failures)
    older = await go_live(client, active, paths)
    await failed_offers(client, active, 4 - early_failures)
    assert older not in booth_publish._publishers[BOOTH_ID]
    await _handle_initiate_handoff(MockWebSocket(), socket_session(backup), {})
    owner, name = (booth_publish, "_kick_session") if pause_at == "kick" else (ingest, "media_path")
    original = getattr(owner, name)
    newer = None

    async def backup_retries(*args):
        nonlocal newer
        monkeypatch.setattr(owner, name, original)
        if incoming_live:
            await failed_offers(client, backup, early_failures)
            newer = await go_live(client, backup, paths)
        await failed_offers(client, backup, attempts)
        if pause_at == "lookup-error":
            raise httpx.ConnectError("First lookup failed")
        return await original(*args)

    monkeypatch.setattr(owner, name, backup_retries)
    await _handle_accept_handoff(MockWebSocket(), socket_session(active), {})
    assert len(booth_publish._publishers[BOOTH_ID]) == 2
    if incoming_live:
        assert newer not in kicks
        assert paths[PATH]["source"]["id"] == newer
    else:
        assert older in kicks
        assert PATH not in paths


@pytest.mark.anyio
@pytest.mark.parametrize("publish_before_kick", [True, False])
async def test_accepting_handoff_suppresses_stale_broadcast_when_superseded(media, monkeypatch, publish_before_kick):
    """Mission Control reselects the outgoing interpreter before the old session is kicked."""
    client, (active, backup), paths, kicks, _ = media
    async with handoff_during_kick(media, monkeypatch) as broadcasts:
        older = paths[PATH]["source"]["id"]
        await _handle_set_active(
            MockWebSocket(),
            session_for(None, granted_role=ROOM_COORDINATOR),
            {"target_id": active, "expected_active_id": backup},
        )
        if publish_before_kick:
            newer = await go_live(client, active, paths)

    assert kicks == [older]
    assert len(broadcasts) == 1
    assert broadcasts[0]["active_interpreter_id"] == active
    if not publish_before_kick:
        # The tab only saw itself selected. Peer loss prompts it to get another ticket.
        assert PATH not in paths
        assert broadcasts[0]["ingest_status"] == "disconnected"
        newer = await go_live(client, active, paths)
    assert paths[PATH]["source"]["id"] == newer


@pytest.mark.anyio
async def test_accepting_handoff_suppresses_stale_broadcast_on_concurrent_stop(media, monkeypatch):
    async with handoff_during_kick(media, monkeypatch) as broadcasts:
        await _handle_set_broadcast_unlocked(
            MockWebSocket(), session_for(None, granted_role=ROOM_COORDINATOR), {"unlocked": False}
        )

    assert len(broadcasts) == 1
    assert broadcasts[0]["broadcast_unlocked"] is False


@pytest.mark.anyio
async def test_accepting_handoff_suppresses_stale_broadcast_on_deletion(media, monkeypatch):
    _, (_, backup), *_ = media
    closing = socket_session(backup)
    async with handoff_during_kick(media, monkeypatch) as broadcasts:
        await booths.remove_booth(EVENT, ROOM, "en")

    await release_participant(closing, immediate=True)
    assert booths.get_booth_sync(BOOTH_ID) is None
    assert broadcasts == []


@pytest.mark.anyio
async def test_failed_handoff_kick_cannot_evict_the_new_live_session(media, monkeypatch):
    """A failed kick must not make the current path source look unowned when the store is full."""
    client, (_, backup), paths, kicks, failure = media
    monkeypatch.setattr(booth_publish, "MAX_SESSIONS_PER_BOOTH", 1)
    media_path = ingest.media_path

    async def recover_on_path_lookup(path):
        failure.clear()
        return await media_path(path)

    monkeypatch.setattr(ingest, "media_path", recover_on_path_lookup)
    async with handoff_during_kick(media, monkeypatch, requested=True):
        newer = await go_live(client, backup, paths)
        failure.append(httpx.ConnectError("media down"))

    assert kicks == []
    assert paths[PATH]["source"]["id"] == newer
    await _handle_leave(socket_session(backup))
    assert kicks == [newer]


@pytest.mark.anyio
async def test_stop_retries_failed_handoff_kick(media, monkeypatch, caplog):
    """MediaMTX failure does not block the handoff. Stop retries the recorded session by ID."""
    client, (active, backup), paths, kicks, failure = media
    session_id = await go_live(client, active, paths)
    await _handle_initiate_handoff(MockWebSocket(), socket_session(active), {})
    ws = MockWebSocket()
    recipient = socket_session(backup)
    recipient.granted_role = INTERPRETER
    scheduled = []

    # Only the incoming interpreter can receive the handoff broadcast.
    monkeypatch.setattr(manager_module, "broadcast_booth_state", broadcast_booth_state)
    monkeypatch.setattr(manager_module, "track_task", scheduled.append)
    failure.append(httpx.ConnectError("media down"))
    manager.add(ws, recipient)
    try:
        with caplog.at_level("WARNING", logger="portal.booth_publish"):
            await _handle_accept_handoff(ws, recipient, {})
    finally:
        manager.remove(ws)

    assert "Could not end the publisher" in caplog.text
    assert session_id not in caplog.text
    assert kicks == []
    assert scheduled == []
    [message] = ws.sent
    assert message["type"] == "booth:state"
    assert message["state"]["active_interpreter_id"] == backup
    assert message["state"]["handoff_state"] == "idle"

    failure.clear()
    # The old session is no longer the path source. Stop can reach it only via its retained record.
    newer = await go_live(client, backup, paths)
    await _handle_set_broadcast_unlocked(
        MockWebSocket(), session_for(None, granted_role=ROOM_COORDINATOR), {"unlocked": False}
    )

    assert kicks == [session_id, newer]
    assert PATH not in paths
