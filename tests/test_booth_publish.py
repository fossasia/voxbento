"""Interpreter booth WHIP publishing requires a single-use ticket (#783).

The session a ticket opens is ended by the portal when its interpreter leaves the booth (#1285).
"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from fastapi_app import app
from portal import booth_publish
from portal import program_ingest as ingest
from portal.config import settings
from portal.globals import booths
from portal.roles import ROOM_COORDINATOR
from portal.websockets import manager as manager_module
from portal.websockets.manager import (
    Session,
    _handle_accept_handoff,
    _handle_join,
    _handle_leave,
    _handle_request_publish_ticket,
    _handle_set_active,
    _handle_set_broadcast_unlocked,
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
    for _ in range(3):
        reply = await request_ticket(active)
        assert await publish(client, token=reply["ticket"], id=str(uuid4())) == 204
    assert live not in booth_publish._publishers[BOOTH_ID]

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
        requester = session_for(coordinator)
    ws = MockWebSocket()

    await _handle_set_active(ws, requester, {"type": "booth:set-active", "target_id": backup})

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
async def test_accepting_handoff_kicks_outgoing_publisher(media):
    """Accepting a mic handoff kicks the displaced interpreter's MediaMTX session."""
    client, (active, backup), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)

    await booths.initiate_handoff(BOOTH_ID, active, "English", PATH)
    await _handle_accept_handoff(MockWebSocket(), socket_session(backup), {})

    assert booths.get_booth_sync(BOOTH_ID).active_interpreter_id == backup
    assert kicks == [session_id]
    assert PATH not in paths


@pytest.mark.anyio
async def test_cancelled_end_publishers_retains_sessions_for_retry(media, monkeypatch):
    """If end_publishers is cancelled mid-kick, remaining sessions stay tracked for a later retry."""
    import asyncio

    from portal import program_ingest

    client, (active, backup), paths, kicks, _ = media
    first_id = await go_live(client, active, paths)
    second_id = await go_live(client, active, paths)

    async def cancel_kick(path, source):
        raise asyncio.CancelledError

    with monkeypatch.context() as mp:
        mp.setattr(program_ingest, "kick", cancel_kick)
        replaced = booth_publish.take_replaced_publishers(BOOTH_ID, backup)
        assert [p.session_id for p in replaced] == [first_id, second_id]
        with pytest.raises(asyncio.CancelledError):
            await booth_publish.end_publishers(replaced)

    restored = booth_publish.take_booth_publishers(BOOTH_ID)
    assert [p.session_id for p in restored] == [first_id, second_id]
    await booth_publish.end_publishers(restored)
    assert kicks == [first_id, second_id]


@pytest.mark.anyio
async def test_restore_does_not_evict_newer_publisher_record(media, monkeypatch):
    """Restoring a full batch of cancelled records does not evict a newer live session."""
    import asyncio

    from portal import program_ingest

    client, (active, backup), paths, kicks, _ = media
    old_ids = [await go_live(client, active, paths) for _ in range(booth_publish.MAX_SESSIONS_PER_BOOTH)]
    replaced = booth_publish.take_replaced_publishers(BOOTH_ID, backup)
    assert len(replaced) == booth_publish.MAX_SESSIONS_PER_BOOTH

    # Simulate a newer session recorded while the old batch is waiting to be kicked.
    await booths.set_active_interpreter(BOOTH_ID, active, backup, "English", PATH)
    newer_id = await go_live(client, backup, paths)

    async def cancel_kick(path, source):
        raise asyncio.CancelledError

    with monkeypatch.context() as mp:
        mp.setattr(program_ingest, "kick", cancel_kick)
        with pytest.raises(asyncio.CancelledError):
            await booth_publish.end_publishers(replaced)

    remaining_ids = [p.session_id for p in booth_publish.take_booth_publishers(BOOTH_ID)]
    assert newer_id in remaining_ids
    for old_id in old_ids:
        assert old_id in remaining_ids
    assert len(remaining_ids) == booth_publish.MAX_SESSIONS_PER_BOOTH + 1
    assert kicks == []


@pytest.mark.anyio
async def test_stalled_ws_recipient_is_dropped_by_broadcast_timeout(monkeypatch):
    """A stalled booth WebSocket times out in broadcast and is dropped without blocking."""
    import asyncio

    class StalledWS:
        async def send_text(self, _text: str) -> None:
            await asyncio.sleep(10)

    class HealthyWS:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send_text(self, text: str) -> None:
            self.sent.append(text)

    stalled = StalledWS()
    healthy = HealthyWS()
    booth_id = "timeout-test-1-en"
    manager_module.manager.add(
        stalled,
        manager_module.Session(
            booth_id=booth_id,
            participant_id=None,
            language="English",
            channel_id=f"{booth_id}-audio",
            granted_role="interpreter",
        ),
    )
    manager_module.manager.add(
        healthy,
        manager_module.Session(
            booth_id=booth_id,
            participant_id=None,
            language="English",
            channel_id=f"{booth_id}-audio",
            granted_role="interpreter",
        ),
    )

    orig_wait_for = asyncio.wait_for

    async def fast_wait_for(coro, timeout=None):
        return await orig_wait_for(coro, timeout=0.01)

    monkeypatch.setattr(manager_module.asyncio, "wait_for", fast_wait_for)
    try:
        await manager_module.manager.broadcast(booth_id, {"type": "booth:state", "state": {}})
        assert len(healthy.sent) == 1
        assert stalled not in manager_module.manager._rooms.get(booth_id, set())
        assert healthy in manager_module.manager._rooms.get(booth_id, set())
    finally:
        manager_module.manager.remove(stalled)
        manager_module.manager.remove(healthy)


@pytest.mark.anyio
async def test_accepting_handoff_reconciles_state_after_kick(media, monkeypatch):
    """If another change lands during end_publishers, the broadcast uses the latest booth state."""
    client, (active, backup), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)

    real_end = booth_publish.end_publishers
    broadcasted = []

    async def hijack_during_kick(publishers, *, only_while_locked=False):
        await real_end(publishers, only_while_locked=only_while_locked)
        # Simulate another coordinator/handoff unlocking/locking during the kick await.
        await booths.set_broadcast_unlocked(BOOTH_ID, False, "English", PATH)

    async def capture_broadcast(booth_id, state):
        broadcasted.append(state)

    monkeypatch.setattr(manager_module, "end_publishers", hijack_during_kick)
    monkeypatch.setattr(manager_module, "broadcast_booth_state", capture_broadcast)

    await booths.initiate_handoff(BOOTH_ID, active, "English", PATH)
    await _handle_accept_handoff(MockWebSocket(), socket_session(backup), {})

    assert kicks == [session_id]
    assert broadcasted[-1]["broadcast_unlocked"] is False
    assert BOOTH_ID not in manager_module._booth_active_locks


@pytest.mark.anyio
async def test_pending_kick_preserves_reselected_active_interpreter(media, monkeypatch):
    """A pending kick for an interpreter selected again is preserved by replace/depart/unowned-source."""
    import asyncio

    from portal import program_ingest

    client, (active, backup), paths, kicks, _ = media
    session_id = await go_live(client, active, paths)

    async def cancel_kick(path, source):
        raise asyncio.CancelledError

    replaced = booth_publish.take_replaced_publishers(BOOTH_ID, backup)
    with monkeypatch.context() as mp:
        mp.setattr(program_ingest, "kick", cancel_kick)
        with pytest.raises(asyncio.CancelledError):
            await booth_publish.end_publishers(replaced)

    # Active interpreter is still selected again and still in booth participants.
    assert booth_publish.take_replaced_publishers(BOOTH_ID, active) == []
    state = await booths.get_booth(BOOTH_ID)
    assert booth_publish.take_departed_publishers(BOOTH_ID, state) == []

    # Ending another publisher does not kick the pending session via _end_unowned_source.
    await booths.set_active_interpreter(BOOTH_ID, active, backup, "English", PATH)
    other_id = await go_live(client, backup, paths)
    # Keep active's session as the reported path source to exercise _end_unowned_source.
    paths[PATH]["source"] = {"type": "webRTCSession", "id": session_id}
    await booths.set_active_interpreter(BOOTH_ID, backup, active, "English", PATH)
    other = booth_publish.take_replaced_publishers(BOOTH_ID, active)
    assert [p.session_id for p in other] == [other_id]
    await booth_publish.end_publishers(other)
    assert kicks == [other_id]
    assert session_id not in kicks

    # Stop / booth deletion cleanup remains unconditional.
    forced = booth_publish.take_booth_publishers(BOOTH_ID)
    assert [p.session_id for p in forced] == [session_id]


@pytest.mark.anyio
async def test_listener_broadcast_and_send_state_time_out_stalled_socket(media, monkeypatch):
    """Stalled listener sockets time out and are removed in both broadcast and send_booth_state."""
    import asyncio

    class StalledWS:
        async def send_text(self, _text: str) -> None:
            await asyncio.sleep(10)

    class HealthyWS:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send_text(self, text: str) -> None:
            self.sent.append(text)

    booth_id = "listener-timeout-test"
    stalled_b = StalledWS()
    healthy_b = HealthyWS()
    manager_module.listener_manager.add(stalled_b, booth_id)
    manager_module.listener_manager.add(healthy_b, booth_id)

    orig_wait_for = asyncio.wait_for

    async def fast_wait_for(coro, timeout=None):
        return await orig_wait_for(coro, timeout=0.01)

    monkeypatch.setattr(manager_module.asyncio, "wait_for", fast_wait_for)
    try:
        await manager_module.listener_manager.broadcast(booth_id, {"type": "booth:state", "state": {}})
        assert len(healthy_b.sent) == 1
        assert stalled_b not in manager_module.listener_manager._rooms.get(booth_id, set())

        stalled_init = StalledWS()
        manager_module.listener_manager.add(stalled_init, BOOTH_ID)
        await manager_module.listener_manager.send_booth_state(stalled_init, BOOTH_ID)
        assert stalled_init not in manager_module.listener_manager._rooms.get(BOOTH_ID, set())
    finally:
        manager_module.listener_manager.remove(stalled_b, booth_id)
        manager_module.listener_manager.remove(healthy_b, booth_id)
        manager_module.listener_manager.remove(stalled_init, BOOTH_ID)


@pytest.mark.anyio
async def test_validation_error_sends_after_releasing_active_lock(media):
    """Rejection error responses in set_active and accept_handoff are sent outside _booth_active_lock."""
    _, (active, backup), _, _, _ = media
    lock_held_on_send: list[bool] = []

    class TrackingWS(MockWebSocket):
        async def send_text(self, text: str) -> None:
            entry = manager_module._booth_active_locks.get(BOOTH_ID)
            lock_held_on_send.append(bool(entry and entry.lock.locked()))
            await super().send_text(text)

    ws = TrackingWS()
    # Stale expected_active_id triggers ValueError in set_active.
    await manager_module._handle_set_active(
        ws, socket_session(active), {"target_id": backup, "expected_active_id": "stale-id"}
    )
    # No pending handoff triggers ValueError in accept_handoff.
    await _handle_accept_handoff(ws, socket_session(backup), {})

    assert lock_held_on_send == [False, False]
    assert len(ws.sent) == 2
    assert BOOTH_ID not in manager_module._booth_active_locks
