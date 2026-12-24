from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect
from httpx import ASGITransport, AsyncClient

from fastapi_app import app
from portal.auth import ADMIN_CSRF_COOKIE, create_user_token, decode_token, generate_admin_csrf_token
from portal.booth_identity import make_booth_id
from portal.booth_state import (
    ALERT_NOTE_MAX_LENGTH,
    ALERT_REASONS,
    COORDINATOR_NOTICE_MAX_LENGTH,
    BoothRegistry,
)
from portal.database import (
    configure,
    create_booth,
    create_event,
    create_room,
    create_user,
    dispose,
    get_session,
    init_db,
    set_booth_membership,
    set_event_membership,
    set_room_membership,
)
from portal.roles import ADMIN, EVENT_OWNER, INTERPRETER, ROOM_COORDINATOR
from portal.routers import admin as admin_router
from portal.websockets import handlers as ws_handlers
from portal.websockets import manager as manager_module
from portal.websockets.manager import (
    ConnectionManager,
    ListenerConnectionManager,
    Session,
    _handle_ack_alert,
    _handle_clear_alert,
    _handle_clear_notice,
    _handle_raise_alert,
    _handle_send_notice,
    listener_booth_state,
)

BOOTH_ID = "pycon2026-14-es"
LANGUAGE = "Spanish"
CHANNEL_ID = f"{BOOTH_ID}-audio"
TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "portal" / "templates"


class MockWebSocket:
    def __init__(self) -> None:
        self.sent_messages: list[str] = []
        self.closed_with: tuple[int, str] | None = None

    async def send_text(self, data: str) -> None:
        self.sent_messages.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with = (code, reason)

    def decoded(self) -> list[dict]:
        return [json.loads(m) for m in self.sent_messages]


async def _join(registry: BoothRegistry, name: str, role: str = INTERPRETER, *, connection_id: str | None = None):
    participant, _ = await registry.join_participant(
        booth_id=BOOTH_ID,
        display_name=name,
        role=role,
        language=LANGUAGE,
        channel_id=CHANNEL_ID,
        connection_id=connection_id,
    )
    return participant


# ── BoothRegistry state unit tests ───────────────────────────────────────────


@pytest.mark.anyio
async def test_interpreter_raises_alert_and_coordinator_acknowledges_and_clears():
    registry = BoothRegistry()
    alice = await _join(registry, "Alice")

    raised = await registry.raise_alert(
        BOOTH_ID, alice.participant_id, "floor_audio", "  Heavy echo on floor  ", LANGUAGE, CHANNEL_ID
    )
    alert = raised["active_alert"]
    assert alert is not None
    assert alert["reason"] == "floor_audio"
    assert alert["reason_label"] == ALERT_REASONS["floor_audio"]
    assert alert["note"] == "Heavy echo on floor"
    assert alert["raised_by_id"] == alice.participant_id
    assert alert["raised_by_name"] == "Alice"
    assert alert["acknowledged_by"] is None
    assert alert["acknowledged_at"] is None

    acked = await registry.acknowledge_alert(BOOTH_ID, ROOM_COORDINATOR, "Jordan Coord", alert_id=alert["alert_id"])
    assert acked["active_alert"]["acknowledged_by"] == "Jordan Coord"
    assert acked["active_alert"]["acknowledged_at"] is not None

    cleared = await registry.clear_alert(BOOTH_ID, requester_role=ROOM_COORDINATOR)
    assert cleared is not None
    assert cleared["active_alert"] is None


@pytest.mark.anyio
async def test_alert_persists_across_interpreter_disconnect():
    """If an interpreter drops because of an audio outage, Mission Control still sees the alert."""
    registry = BoothRegistry()
    alice = await _join(registry, "Alice", connection_id="conn-1")
    await registry.raise_alert(BOOTH_ID, alice.participant_id, "floor_audio", "No floor audio", LANGUAGE, CHANNEL_ID)

    state = await registry.disconnect_participant(BOOTH_ID, alice.participant_id, "conn-1")
    assert state is not None
    assert state["active_alert"] is not None
    assert state["active_alert"]["reason"] == "floor_audio"


@pytest.mark.anyio
async def test_alert_validation_and_stale_acknowledgement_guard():
    registry = BoothRegistry()
    alice = await _join(registry, "Alice")

    with pytest.raises(ValueError, match="valid alert reason"):
        await registry.raise_alert(BOOTH_ID, alice.participant_id, "not_a_reason", "", LANGUAGE, CHANNEL_ID)

    with pytest.raises(ValueError, match="must not exceed"):
        await registry.raise_alert(
            BOOTH_ID, alice.participant_id, "floor_audio", "x" * (ALERT_NOTE_MAX_LENGTH + 1), LANGUAGE, CHANNEL_ID
        )

    with pytest.raises(ValueError, match="Join the booth"):
        await registry.raise_alert(BOOTH_ID, "unknown-id", "floor_audio", "", LANGUAGE, CHANNEL_ID)

    first = await registry.raise_alert(BOOTH_ID, alice.participant_id, "floor_audio", "", LANGUAGE, CHANNEL_ID)
    second = await registry.raise_alert(BOOTH_ID, alice.participant_id, "need_coordinator", "", LANGUAGE, CHANNEL_ID)
    assert second["active_alert"]["alert_id"] != first["active_alert"]["alert_id"]

    with pytest.raises(ValueError, match="alert has changed"):
        await registry.acknowledge_alert(
            BOOTH_ID, ROOM_COORDINATOR, "Jordan", alert_id=first["active_alert"]["alert_id"]
        )


@pytest.mark.anyio
async def test_interpreter_cannot_acknowledge_or_send_notices_but_can_clear_own_booth_alert():
    registry = BoothRegistry()
    alice = await _join(registry, "Alice")
    bob = await _join(registry, "Bob")
    await registry.raise_alert(BOOTH_ID, alice.participant_id, "speaker_pace", "", LANGUAGE, CHANNEL_ID)

    with pytest.raises(PermissionError):
        await registry.acknowledge_alert(BOOTH_ID, INTERPRETER, "Alice")

    with pytest.raises(PermissionError):
        await registry.send_coordinator_notice(BOOTH_ID, INTERPRETER, "Alice", "Starting soon", LANGUAGE, CHANNEL_ID)

    with pytest.raises(PermissionError):
        await registry.clear_coordinator_notice(BOOTH_ID, INTERPRETER)

    with pytest.raises(PermissionError):
        await registry.clear_alert(BOOTH_ID, requester_role=INTERPRETER, requester_id=None)

    # Another joined interpreter who did not raise the alert cannot clear it.
    with pytest.raises(PermissionError, match="who raised this alert"):
        await registry.clear_alert(BOOTH_ID, requester_role=INTERPRETER, requester_id=bob.participant_id)

    # The raising interpreter can clear their own alert.
    cleared = await registry.clear_alert(BOOTH_ID, requester_role=INTERPRETER, requester_id=alice.participant_id)
    assert cleared is not None
    assert cleared["active_alert"] is None


@pytest.mark.anyio
async def test_stale_clear_ids_leave_newer_alert_and_notice_intact():
    registry = BoothRegistry()
    alice = await _join(registry, "Alice")

    first_alert = (
        await registry.raise_alert(BOOTH_ID, alice.participant_id, "floor_audio", "v1", LANGUAGE, CHANNEL_ID)
    )["active_alert"]
    second_state = await registry.raise_alert(
        BOOTH_ID, alice.participant_id, "need_coordinator", "v2", LANGUAGE, CHANNEL_ID
    )
    second_alert = second_state["active_alert"]

    # Clearing with the old alert_id leaves the replacement alert intact.
    unchanged = await registry.clear_alert(BOOTH_ID, requester_role=ROOM_COORDINATOR, alert_id=first_alert["alert_id"])
    assert unchanged is not None
    assert unchanged["active_alert"]["alert_id"] == second_alert["alert_id"]
    assert unchanged["state_version"] == second_state["state_version"]

    # Clearing with the current alert_id succeeds and advances state_version.
    cleared = await registry.clear_alert(BOOTH_ID, requester_role=ROOM_COORDINATOR, alert_id=second_alert["alert_id"])
    assert cleared is not None
    assert cleared["active_alert"] is None
    assert cleared["state_version"] > second_state["state_version"]

    first_notice = (
        await registry.send_coordinator_notice(BOOTH_ID, ROOM_COORDINATOR, "Ops", "First", LANGUAGE, CHANNEL_ID)
    )["coordinator_notice"]
    second_notice_state = await registry.send_coordinator_notice(
        BOOTH_ID, ROOM_COORDINATOR, "Ops", "Second", LANGUAGE, CHANNEL_ID
    )
    second_notice = second_notice_state["coordinator_notice"]

    unchanged_notice = await registry.clear_coordinator_notice(
        BOOTH_ID, ROOM_COORDINATOR, notice_id=first_notice["notice_id"]
    )
    assert unchanged_notice is not None
    assert unchanged_notice["coordinator_notice"]["notice_id"] == second_notice["notice_id"]
    assert unchanged_notice["state_version"] == second_notice_state["state_version"]

    cleared_notice = await registry.clear_coordinator_notice(
        BOOTH_ID, ROOM_COORDINATOR, notice_id=second_notice["notice_id"]
    )
    assert cleared_notice is not None
    assert cleared_notice["coordinator_notice"] is None
    assert cleared_notice["state_version"] > second_notice_state["state_version"]


@pytest.mark.anyio
@pytest.mark.parametrize("role", [ROOM_COORDINATOR, EVENT_OWNER, ADMIN])
async def test_coordinator_notice_reaches_late_joining_interpreter_and_clears(role):
    registry = BoothRegistry()

    sent = await registry.send_coordinator_notice(
        BOOTH_ID, role, "Ops Lead", "  Speaker switching to Relay in 1 min.  ", LANGUAGE, CHANNEL_ID
    )
    notice = sent["coordinator_notice"]
    assert notice is not None
    assert notice["body"] == "Speaker switching to Relay in 1 min."
    assert notice["sender_name"] == "Ops Lead"

    # An interpreter joining afterwards receives the active notice in initial booth state.
    _, join_state = await registry.join_participant(
        booth_id=BOOTH_ID,
        display_name="Alice",
        role=INTERPRETER,
        language=LANGUAGE,
        channel_id=CHANNEL_ID,
    )
    assert join_state["coordinator_notice"]["notice_id"] == notice["notice_id"]

    cleared = await registry.clear_coordinator_notice(BOOTH_ID, role)
    assert cleared is not None
    assert cleared["coordinator_notice"] is None


@pytest.mark.anyio
async def test_notice_validation_and_empty_booth_clear_does_not_create_booth():
    registry = BoothRegistry()

    assert await registry.clear_coordinator_notice(BOOTH_ID, ROOM_COORDINATOR) is None
    assert await registry.clear_alert(BOOTH_ID, requester_role=ROOM_COORDINATOR) is None
    assert await registry.get_booth(BOOTH_ID) is None

    with pytest.raises(ValueError, match="cannot be empty"):
        await registry.send_coordinator_notice(BOOTH_ID, ROOM_COORDINATOR, "Ops", "   ", LANGUAGE, CHANNEL_ID)

    with pytest.raises(ValueError, match="must not exceed"):
        await registry.send_coordinator_notice(
            BOOTH_ID, ROOM_COORDINATOR, "Ops", "a" * (COORDINATOR_NOTICE_MAX_LENGTH + 1), LANGUAGE, CHANNEL_ID
        )


# ── WebSocket handler, broadcast & privacy boundary tests ────────────────────


@pytest.mark.anyio
async def test_ws_handlers_roundtrip_and_listener_privacy(monkeypatch):
    registry = BoothRegistry()
    conn_mgr = ConnectionManager()
    list_mgr = ListenerConnectionManager()
    monkeypatch.setattr(manager_module, "booths", registry)
    monkeypatch.setattr(manager_module, "manager", conn_mgr)
    monkeypatch.setattr(manager_module, "listener_manager", list_mgr)

    alice = await _join(registry, "Alice")

    interp_ws = MockWebSocket()
    interp_session = Session(
        booth_id=BOOTH_ID,
        participant_id=alice.participant_id,
        language=LANGUAGE,
        channel_id=CHANNEL_ID,
        granted_role=INTERPRETER,
        display_name="Alice",
    )
    coord_ws = MockWebSocket()
    coord_session = Session(
        booth_id=BOOTH_ID,
        participant_id=None,  # Observer mode (Mission Control)
        language=LANGUAGE,
        channel_id=CHANNEL_ID,
        granted_role=ROOM_COORDINATOR,
        display_name="Sam Coordinator",
    )
    listener_ws = MockWebSocket()

    conn_mgr.add(interp_ws, interp_session)
    conn_mgr.add(coord_ws, coord_session)
    list_mgr.add(listener_ws, BOOTH_ID)

    # Prime the listener with initial status so subsequent alert/notice broadcasts prove zero leakage & no fan-out.
    initial = await registry.get_booth(BOOTH_ID)
    assert initial is not None
    await list_mgr.broadcast_booth_state(BOOTH_ID, initial)
    assert len(listener_ws.decoded()) == 1
    assert "active_alert" not in listener_ws.decoded()[0]["state"]
    assert "coordinator_notice" not in listener_ws.decoded()[0]["state"]

    # 1. Interpreter raises alert → Mission Control observer receives it immediately.
    await _handle_raise_alert(interp_ws, interp_session, {"reason": "relay_monitor", "note": "No relay sound"})
    coord_msgs = coord_ws.decoded()
    assert coord_msgs[-1]["type"] == "booth:state"
    alert = coord_msgs[-1]["state"]["active_alert"]
    assert alert["reason"] == "relay_monitor"
    assert alert["note"] == "No relay sound"
    assert alert["raised_by_name"] == "Alice"

    # 2. Coordinator acknowledges alert in observer mode using server-trusted display_name (ignoring spoofed name).
    await _handle_ack_alert(coord_ws, coord_session, {"alert_id": alert["alert_id"], "sender_name": "Spoofed"})
    interp_msgs = interp_ws.decoded()
    assert interp_msgs[-1]["state"]["active_alert"]["acknowledged_by"] == "Sam Coordinator"

    # 3. Coordinator sends live notice in observer mode → interpreter receives it.
    await _handle_send_notice(coord_ws, coord_session, {"body": "Keynote delayed 5 min", "sender_name": "Spoofed"})
    interp_msgs = interp_ws.decoded()
    assert interp_msgs[-1]["state"]["coordinator_notice"]["body"] == "Keynote delayed 5 min"
    assert interp_msgs[-1]["state"]["coordinator_notice"]["sender_name"] == "Sam Coordinator"

    # 4. Coordinator clears alert and notice.
    await _handle_clear_alert(coord_ws, coord_session, {})
    assert interp_ws.decoded()[-1]["state"]["active_alert"] is None
    await _handle_clear_notice(coord_ws, coord_session, {})
    assert interp_ws.decoded()[-1]["state"]["coordinator_notice"] is None

    # Listener-safe projection never exposes internal operational signals or triggers extra listener frames.
    assert len(listener_ws.decoded()) == 1
    filtered = listener_booth_state(coord_msgs[-1]["state"])
    assert "active_alert" not in filtered
    assert "coordinator_notice" not in filtered


@pytest.mark.anyio
async def test_ws_handlers_reject_invalid_types_and_unauthorized_roles(monkeypatch):
    registry = BoothRegistry()
    conn_mgr = ConnectionManager()
    list_mgr = ListenerConnectionManager()
    monkeypatch.setattr(manager_module, "booths", registry)
    monkeypatch.setattr(manager_module, "manager", conn_mgr)
    monkeypatch.setattr(manager_module, "listener_manager", list_mgr)

    alice = await _join(registry, "Alice")
    interp_ws = MockWebSocket()
    interp_session = Session(
        booth_id=BOOTH_ID,
        participant_id=alice.participant_id,
        language=LANGUAGE,
        channel_id=CHANNEL_ID,
        granted_role=INTERPRETER,
    )
    coord_ws = MockWebSocket()
    coord_session = Session(
        booth_id=BOOTH_ID,
        participant_id=None,
        language=LANGUAGE,
        channel_id=CHANNEL_ID,
        granted_role=ROOM_COORDINATOR,
    )

    await _handle_raise_alert(interp_ws, interp_session, {"reason": 123, "note": ""})
    assert interp_ws.decoded()[-1]["type"] == "booth:error"

    await _handle_raise_alert(interp_ws, interp_session, {"reason": "floor_audio", "note": ["bad"]})
    assert interp_ws.decoded()[-1]["type"] == "booth:error"

    await _handle_ack_alert(coord_ws, coord_session, {"alert_id": 999})
    assert coord_ws.decoded()[-1]["type"] == "booth:error"

    await _handle_send_notice(interp_ws, interp_session, {"body": "Unauthorized"})
    assert interp_ws.decoded()[-1]["type"] == "booth:error"

    await _handle_send_notice(coord_ws, coord_session, {"body": None})
    assert coord_ws.decoded()[-1]["type"] == "booth:error"

    await _handle_clear_notice(interp_ws, interp_session, {})
    assert interp_ws.decoded()[-1]["type"] == "booth:error"

    await _handle_clear_alert(coord_ws, coord_session, {"alert_id": 123})
    assert coord_ws.decoded()[-1]["type"] == "booth:error"

    await _handle_clear_notice(coord_ws, coord_session, {"notice_id": ["bad"]})
    assert coord_ws.decoded()[-1]["type"] == "booth:error"


@pytest.mark.anyio
async def test_observer_send_notice_creates_booth_with_canonical_channel_id(monkeypatch):
    """Sending a notice before anyone joins must use the canonical MediaMTX path, not '<booth_id>-audio'."""
    registry = BoothRegistry()
    conn_mgr = ConnectionManager()
    list_mgr = ListenerConnectionManager()
    monkeypatch.setattr(manager_module, "booths", registry)
    monkeypatch.setattr(manager_module, "manager", conn_mgr)
    monkeypatch.setattr(manager_module, "listener_manager", list_mgr)

    coord_ws = MockWebSocket()
    coord_session = Session(
        booth_id=BOOTH_ID,
        participant_id=None,
        language=LANGUAGE,
        channel_id=f"{BOOTH_ID}-audio",
        granted_role=ROOM_COORDINATOR,
        display_name="Ops Lead",
    )
    conn_mgr.add(coord_ws, coord_session)

    await _handle_send_notice(coord_ws, coord_session, {"body": "Standby for keynote"})
    booth = await registry.get_booth(BOOTH_ID)
    assert booth is not None
    assert booth["channel_id"] == "pycon2026/14/es"
    assert booth["mediamtx_path"] == "pycon2026/14/es"
    assert booth["state_version"] >= 1


@pytest.mark.anyio
async def test_state_version_remains_monotonic_across_booth_deletion_and_recreation():
    """Deleting and recreating a booth must not reset state_version below prior observer versions."""
    registry = BoothRegistry()
    alice = await _join(registry, "Alice")
    raised = await registry.raise_alert(BOOTH_ID, alice.participant_id, "floor_audio", "Echo", LANGUAGE, CHANNEL_ID)
    before_delete_version = raised["state_version"]

    await registry.remove_booth("pycon2026", 14, "es")
    assert await registry.get_booth(BOOTH_ID) is None

    recreated = await registry.send_coordinator_notice(
        BOOTH_ID, ROOM_COORDINATOR, "Ops Lead", "Back online", LANGUAGE, "pycon2026/14/es"
    )
    assert recreated["state_version"] > before_delete_version


@pytest.mark.anyio
async def test_state_version_advances_for_handoff_and_chat_without_marking_dirty():
    """Handoff and chat snapshots must bump state_version while leaving dirty/attendance tracking unchanged."""
    registry = BoothRegistry()
    alice = await _join(registry, "Alice")
    await _join(registry, "Bob")
    # Drain join dirty records so we can verify handoff/chat do not mark the booth dirty.
    await registry.take_changes()
    initial = await registry.get_booth(BOOTH_ID)
    assert initial is not None
    v0 = initial["state_version"]

    offered = await registry.initiate_handoff(BOOTH_ID, alice.participant_id, LANGUAGE, CHANNEL_ID)
    assert offered["handoff_state"] == "offered"
    assert offered["state_version"] > v0

    canceled = await registry.cancel_handoff(BOOTH_ID, alice.participant_id, LANGUAGE, CHANNEL_ID)
    assert canceled["handoff_state"] == "idle"
    assert canceled["state_version"] > offered["state_version"]

    # Calling cancel_handoff while already idle also yields a strictly newer version.
    idle_repeat = await registry.cancel_handoff(BOOTH_ID, alice.participant_id, LANGUAGE, CHANNEL_ID)
    assert idle_repeat["handoff_state"] == "idle"
    assert idle_repeat["state_version"] > canceled["state_version"]

    _, after_chat = await registry.add_chat_message(BOOTH_ID, alice.participant_id, "Ready", LANGUAGE, CHANNEL_ID)
    assert after_chat["state_version"] > idle_repeat["state_version"]
    assert await registry.take_changes() == {}


@pytest.mark.anyio
async def test_ws_booth_dispatches_alert_and_notice_messages(monkeypatch):
    """Exercise the real ws_booth loop for interpreter alerts and coordinator notices."""
    registry = BoothRegistry()
    conn_mgr = ConnectionManager()
    list_mgr = ListenerConnectionManager()
    monkeypatch.setattr(manager_module, "booths", registry)
    monkeypatch.setattr(manager_module, "manager", conn_mgr)
    monkeypatch.setattr(manager_module, "listener_manager", list_mgr)
    monkeypatch.setattr(ws_handlers, "manager", conn_mgr)

    @asynccontextmanager
    async def fake_session():
        yield object()

    monkeypatch.setattr(ws_handlers, "get_session", fake_session)
    monkeypatch.setattr(
        ws_handlers,
        "get_user_by_id",
        AsyncMock(return_value=SimpleNamespace(is_active=True, sessions_valid_after=None, display_name="Dana Lead")),
    )
    monkeypatch.setattr(ws_handlers, "resolve_ws_auth", AsyncMock(return_value={"sub": "42", "user": True}))
    monkeypatch.setattr(ws_handlers, "resolve_booth_role", AsyncMock(return_value=ROOM_COORDINATOR))
    monkeypatch.setattr(ws_handlers, "get_booth_language_name", AsyncMock(return_value=LANGUAGE))

    incoming = iter(
        [
            json.dumps({"type": "booth:join", "display_name": "Dana Lead", "role": ROOM_COORDINATOR}),
            json.dumps({"type": "booth:raise-alert", "reason": "floor_audio", "note": "Dropouts"}),
            json.dumps({"type": "booth:ack-alert"}),
            json.dumps({"type": "booth:send-notice", "body": "Switching to backup feed"}),
            json.dumps({"type": "booth:clear-alert"}),
            json.dumps({"type": "booth:clear-notice"}),
        ]
    )

    class ScriptedWS(MockWebSocket):
        async def accept(self) -> None:
            return None

        async def close(self, code: int = 1000, reason: str = "") -> None:
            return None

        async def receive_text(self) -> str:
            try:
                return next(incoming)
            except StopIteration:
                raise WebSocketDisconnect() from None

    ws = ScriptedWS()
    await ws_handlers.ws_booth(ws, BOOTH_ID)

    states = [m["state"] for m in ws.decoded() if m.get("type") == "booth:state"]
    assert any(s["active_alert"] and s["active_alert"]["reason"] == "floor_audio" for s in states)
    assert any(s["active_alert"] and s["active_alert"]["acknowledged_by"] == "Dana Lead" for s in states)
    assert any(
        s["coordinator_notice"]
        and s["coordinator_notice"]["body"] == "Switching to backup feed"
        and s["coordinator_notice"]["sender_name"] == "Dana Lead"
        for s in states
    )
    assert states[-1]["active_alert"] is None
    assert states[-1]["coordinator_notice"] is None


# ── Template wiring smoke tests ──────────────────────────────────────────────


def test_booth_and_mission_control_templates_expose_signal_controls():
    booth_html = (TEMPLATES_DIR / "interpreter_booth.html").read_text(encoding="utf-8")
    assert "id='coordinator-notice-banner'" in booth_html
    assert "id='signal-coordinator-btn'" in booth_html
    assert "SIGNAL COORDINATOR" in booth_html
    assert "id='booth-alert-bar'" in booth_html
    for reason in ALERT_REASONS:
        assert f"data-alert-reason='{reason}'" in booth_html

    mc_html = (TEMPLATES_DIR / "mission_control" / "grid.html").read_text(encoding="utf-8")
    assert 'id="mc-notice-dialog"' in mc_html
    assert 'id="mc-notice-form"' in mc_html
    assert "data-notice-preset=" in mc_html

    css_dir = TEMPLATES_DIR.parent / "static" / "css"
    admin_css = (css_dir / "admin.css").read_text(encoding="utf-8")
    assert ".mc-notice-dialog [hidden]" in admin_css
    assert ".ul-dialog-actions { display: flex; flex-wrap: wrap;" in admin_css
    interp_css = (css_dir / "interpreter.css").read_text(encoding="utf-8")
    assert ".booth-alert-bar [hidden]" in interp_css


# ── Server-side room notice HTTP API & unavailable-observer regressions ──────


def _csrf_auth(user_token: str, *, origin: str | None = "http://test") -> tuple[dict[str, str], dict[str, str]]:
    jti = str(decode_token(user_token).get("jti") or "anonymous")
    csrf = generate_admin_csrf_token(jti)
    cookies = {"user_token": user_token, ADMIN_CSRF_COOKIE: csrf}
    headers = {"X-CSRF-Token": csrf}
    if origin is not None:
        headers["Origin"] = origin
    return cookies, headers


@pytest.fixture
async def room_notice_world(monkeypatch):
    configure("sqlite+aiosqlite://")
    await init_db()
    registry = BoothRegistry()
    conn_mgr = ConnectionManager()
    list_mgr = ListenerConnectionManager()
    monkeypatch.setattr(admin_router, "booths", registry)
    monkeypatch.setattr(manager_module, "booths", registry)
    monkeypatch.setattr(manager_module, "manager", conn_mgr)
    monkeypatch.setattr(manager_module, "listener_manager", list_mgr)

    async with get_session() as s:
        event = await create_event(s, slug="summit", display_name="Summit 2026")
        hall = await create_room(s, event_id=event.id, display_name="Main Hall")
        side = await create_room(s, event_id=event.id, display_name="Side Room")
        es = await create_booth(s, event_id=event.id, room_id=hall.id, language_code="es", language_name="Spanish")
        fr = await create_booth(s, event_id=event.id, room_id=hall.id, language_code="fr", language_name="French")
        de = await create_booth(s, event_id=event.id, room_id=side.id, language_code="de", language_name="German")

        owner = await create_user(s, email="owner@example.org", display_name="Event Owner")
        coord = await create_user(s, email="coord@example.org", display_name="Coord Lead")
        booth_coord = await create_user(s, email="boothcoord@example.org", display_name="Spanish Coord")
        interp = await create_user(s, email="interp@example.org", display_name="Alice Interp")
        outsider = await create_user(s, email="outsider@example.org", display_name="Outsider")

        await set_event_membership(s, user_id=owner.id, event_id=event.id, role=EVENT_OWNER)
        await set_room_membership(s, user_id=coord.id, room_id=hall.id, role=ROOM_COORDINATOR)
        await set_booth_membership(s, user_id=booth_coord.id, booth_id=es.id, role=ROOM_COORDINATOR)
        await set_booth_membership(s, user_id=interp.id, booth_id=es.id, role=INTERPRETER)

        tokens = {
            "owner": create_user_token(user_id=owner.id, email=owner.email),
            "coord": create_user_token(user_id=coord.id, email=coord.email),
            "booth_coord": create_user_token(user_id=booth_coord.id, email=booth_coord.email),
            "interp": create_user_token(user_id=interp.id, email=interp.email),
            "outsider": create_user_token(user_id=outsider.id, email=outsider.email),
        }
        world = {
            "hall_id": hall.id,
            "side_id": side.id,
            "es_booth_id": make_booth_id(event.slug, hall.id, es.language_code),
            "fr_booth_id": make_booth_id(event.slug, hall.id, fr.language_code),
            "de_booth_id": make_booth_id(event.slug, side.id, de.language_code),
            "es_path": es.mediamtx_path,
            "fr_path": fr.mediamtx_path,
            "tokens": tokens,
            "registry": registry,
            "conn_mgr": conn_mgr,
            "list_mgr": list_mgr,
        }
    try:
        yield world
    finally:
        await dispose()


@pytest.mark.anyio
async def test_room_notice_server_fanout_delivers_when_observer_connection_unavailable(room_notice_world):
    """A room notice stored and fanned out on the server reaches online and late-joining
    interpreters even when Mission Control has no open observer WebSocket for those booths."""
    registry: BoothRegistry = room_notice_world["registry"]
    conn_mgr: ConnectionManager = room_notice_world["conn_mgr"]
    list_mgr: ListenerConnectionManager = room_notice_world["list_mgr"]
    es_id = room_notice_world["es_booth_id"]
    fr_id = room_notice_world["fr_booth_id"]
    de_id = room_notice_world["de_booth_id"]

    # Interpreter Alice is online in ES; zero coordinator observer sockets are connected.
    alice, _ = await registry.join_participant(
        booth_id=es_id,
        display_name="Alice Interp",
        role=INTERPRETER,
        language="Spanish",
        channel_id=room_notice_world["es_path"],
    )
    interp_ws = MockWebSocket()
    conn_mgr.add(
        interp_ws,
        Session(
            booth_id=es_id,
            participant_id=alice.participant_id,
            language="Spanish",
            channel_id=room_notice_world["es_path"],
            granted_role=INTERPRETER,
            display_name="Alice Interp",
        ),
    )
    listener_ws = MockWebSocket()
    list_mgr.add(listener_ws, es_id)
    initial_es = await registry.get_booth(es_id)
    assert initial_es is not None
    await list_mgr.broadcast_booth_state(es_id, initial_es)

    cookies, headers = _csrf_auth(room_notice_world["tokens"]["coord"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        res = await http.post(
            f"/api/rooms/{room_notice_world['hall_id']}/notices",
            json={"body": "  Keynote starts in 2 min  "},
            cookies=cookies,
            headers=headers,
        )

    assert res.status_code == 200
    payload = res.json()
    assert payload["updated"] == 2
    assert payload["total"] == 2
    assert set(payload["notice_ids"].keys()) == {es_id, fr_id}
    assert {state["booth_id"] for state in payload["states"]} == {es_id, fr_id}

    # Online interpreter in ES received the notice immediately via server fan-out.
    es_messages = interp_ws.decoded()
    assert es_messages[-1]["type"] == "booth:state"
    es_notice = es_messages[-1]["state"]["coordinator_notice"]
    assert es_notice["body"] == "Keynote starts in 2 min"
    assert es_notice["sender_name"] == "Coord Lead"
    assert es_notice["notice_id"] == payload["notice_ids"][es_id]

    # A late-joining interpreter in FR receives the server-stored notice on join.
    _, fr_join_state = await registry.join_participant(
        booth_id=fr_id,
        display_name="Bob Interp",
        role=INTERPRETER,
        language="French",
        channel_id=room_notice_world["fr_path"],
    )
    assert fr_join_state["coordinator_notice"]["body"] == "Keynote starts in 2 min"
    assert fr_join_state["coordinator_notice"]["notice_id"] == payload["notice_ids"][fr_id]

    # Sibling room's booth was untouched and public listeners never received the notice.
    assert await registry.get_booth(de_id) is None
    assert len(listener_ws.decoded()) == 1
    assert "coordinator_notice" not in listener_ws.decoded()[0]["state"]


@pytest.mark.anyio
async def test_room_notice_clear_respects_notice_ids_and_preserves_newer_replacement(room_notice_world):
    registry: BoothRegistry = room_notice_world["registry"]
    conn_mgr: ConnectionManager = room_notice_world["conn_mgr"]
    es_id = room_notice_world["es_booth_id"]
    fr_id = room_notice_world["fr_booth_id"]

    alice, _ = await registry.join_participant(
        booth_id=es_id,
        display_name="Alice Interp",
        role=INTERPRETER,
        language="Spanish",
        channel_id=room_notice_world["es_path"],
    )
    interp_ws = MockWebSocket()
    conn_mgr.add(
        interp_ws,
        Session(
            booth_id=es_id,
            participant_id=alice.participant_id,
            language="Spanish",
            channel_id=room_notice_world["es_path"],
            granted_role=INTERPRETER,
            display_name="Alice Interp",
        ),
    )

    cookies, headers = _csrf_auth(room_notice_world["tokens"]["coord"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        sent = await http.post(
            f"/api/rooms/{room_notice_world['hall_id']}/notices",
            json={"body": "Initial room notice"},
            cookies=cookies,
            headers=headers,
        )
        assert sent.status_code == 200
        captured_ids = sent.json()["notice_ids"]

        # Another coordinator replaces FR's notice before the room clear arrives.
        replaced_fr = await registry.send_coordinator_notice(
            fr_id, EVENT_OWNER, "Event Owner", "Newer French notice", "French", room_notice_world["fr_path"]
        )
        newer_fr_id = replaced_fr["coordinator_notice"]["notice_id"]

        cleared = await http.request(
            "DELETE",
            f"/api/rooms/{room_notice_world['hall_id']}/notices",
            json={"notice_ids": captured_ids},
            cookies=cookies,
            headers=headers,
        )
        assert cleared.status_code == 200
        clear_payload = cleared.json()
        assert clear_payload["cleared"] == 1
        assert clear_payload["preserved"] == 1
        assert clear_payload["total"] == 2
        by_booth = {s["booth_id"]: s for s in clear_payload["states"]}
        assert by_booth[es_id]["coordinator_notice"] is None
        assert by_booth[fr_id]["coordinator_notice"]["notice_id"] == newer_fr_id
        # Online ES interpreter received the clear broadcast.
        assert interp_ws.decoded()[-1]["state"]["coordinator_notice"] is None

        # Repeating a clear on an already-cleared booth reconciles client state without error.
        repeat = await http.request(
            "DELETE",
            f"/api/rooms/{room_notice_world['hall_id']}/notices",
            json={"notice_ids": {es_id: captured_ids[es_id]}},
            cookies=cookies,
            headers=headers,
        )
        assert repeat.status_code == 200
        repeat_payload = repeat.json()
        assert repeat_payload["cleared"] == 0
        assert repeat_payload["preserved"] == 0
        assert repeat_payload["total"] == 1
        assert repeat_payload["states"][0]["booth_id"] == es_id
        assert repeat_payload["states"][0]["coordinator_notice"] is None


@pytest.mark.anyio
async def test_room_notice_booth_scoped_coordinator_cannot_touch_sibling_booths(room_notice_world):
    registry: BoothRegistry = room_notice_world["registry"]
    es_id = room_notice_world["es_booth_id"]
    fr_id = room_notice_world["fr_booth_id"]

    owner_cookies, owner_headers = _csrf_auth(room_notice_world["tokens"]["owner"])
    booth_coord_cookies, booth_coord_headers = _csrf_auth(room_notice_world["tokens"]["booth_coord"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        seed = await http.post(
            f"/api/rooms/{room_notice_world['hall_id']}/notices",
            json={"body": "Owner room notice"},
            cookies=owner_cookies,
            headers=owner_headers,
        )
        assert seed.status_code == 200
        seed_ids = seed.json()["notice_ids"]

        # Booth-level coordinator assigned only to ES can only update ES, never sibling FR.
        update = await http.post(
            f"/api/rooms/{room_notice_world['hall_id']}/notices",
            json={"body": "Spanish booth update"},
            cookies=booth_coord_cookies,
            headers=booth_coord_headers,
        )
        assert update.status_code == 200
        update_payload = update.json()
        assert update_payload["updated"] == 1
        assert update_payload["total"] == 1
        assert list(update_payload["notice_ids"].keys()) == [es_id]
        es_after = await registry.get_booth(es_id)
        fr_after = await registry.get_booth(fr_id)
        assert es_after is not None and es_after["coordinator_notice"]["body"] == "Spanish booth update"
        assert fr_after is not None and fr_after["coordinator_notice"]["body"] == "Owner room notice"

        # Passing FR's notice_id in DELETE must still ignore FR for this booth-scoped coordinator.
        clear = await http.request(
            "DELETE",
            f"/api/rooms/{room_notice_world['hall_id']}/notices",
            json={"notice_ids": {es_id: update_payload["notice_ids"][es_id], fr_id: seed_ids[fr_id]}},
            cookies=booth_coord_cookies,
            headers=booth_coord_headers,
        )
        assert clear.status_code == 200
        clear_payload = clear.json()
        assert clear_payload["cleared"] == 1
        assert clear_payload["total"] == 1
        es_final = await registry.get_booth(es_id)
        fr_final = await registry.get_booth(fr_id)
        assert es_final is not None and es_final["coordinator_notice"] is None
        assert fr_final is not None and fr_final["coordinator_notice"]["body"] == "Owner room notice"


@pytest.mark.anyio
async def test_room_notice_api_enforces_auth_csrf_origin_and_payload_validation(room_notice_world):
    hall_url = f"/api/rooms/{room_notice_world['hall_id']}/notices"
    coord_cookies, coord_headers = _csrf_auth(room_notice_world["tokens"]["coord"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        # Unauthenticated, plain interpreter, and outsider users are forbidden.
        assert (await http.post(hall_url, json={"body": "Hi"}, headers={"Origin": "http://test"})).status_code == 403
        for role_key in ("interp", "outsider"):
            c, h = _csrf_auth(room_notice_world["tokens"][role_key])
            assert (await http.post(hall_url, json={"body": "Hi"}, cookies=c, headers=h)).status_code == 403
            assert (await http.request("DELETE", hall_url, json={}, cookies=c, headers=h)).status_code == 403

        # Missing CSRF token is rejected.
        no_csrf_cookies = {"user_token": room_notice_world["tokens"]["coord"]}
        assert (
            await http.post(hall_url, json={"body": "Hi"}, cookies=no_csrf_cookies, headers={"Origin": "http://test"})
        ).status_code == 403
        assert (
            await http.request("DELETE", hall_url, json={}, cookies=no_csrf_cookies, headers={"Origin": "http://test"})
        ).status_code == 403

        # Missing or cross-origin Origin header is rejected.
        no_origin_cookies, no_origin_headers = _csrf_auth(room_notice_world["tokens"]["coord"], origin=None)
        bad_origin_cookies, bad_origin_headers = _csrf_auth(
            room_notice_world["tokens"]["coord"], origin="https://evil.example"
        )
        assert (
            await http.post(hall_url, json={"body": "Hi"}, cookies=no_origin_cookies, headers=no_origin_headers)
        ).status_code == 403
        assert (
            await http.post(hall_url, json={"body": "Hi"}, cookies=bad_origin_cookies, headers=bad_origin_headers)
        ).status_code == 403
        assert (
            await http.request("DELETE", hall_url, json={}, cookies=bad_origin_cookies, headers=bad_origin_headers)
        ).status_code == 403

        # Malformed payloads return 400.
        for bad_payload in (
            {"body": ""},
            {"body": "   "},
            {"body": 123},
            {"body": "x" * (COORDINATOR_NOTICE_MAX_LENGTH + 1)},
        ):
            res = await http.post(hall_url, json=bad_payload, cookies=coord_cookies, headers=coord_headers)
            assert res.status_code == 400

        res = await http.post(
            hall_url,
            content="{not-json",
            cookies=coord_cookies,
            headers={**coord_headers, "Content-Type": "application/json"},
        )
        assert res.status_code == 400

        for bad_delete in ({"notice_ids": "bad"}, {"notice_ids": {"es": 123}}, {"notice_ids": {"es": "  "}}):
            res = await http.request("DELETE", hall_url, json=bad_delete, cookies=coord_cookies, headers=coord_headers)
            assert res.status_code == 400


@pytest.mark.anyio
async def test_room_notice_paused_first_broadcast_does_not_block_other_booths_or_clobber_concurrent_replacement(
    room_notice_world, monkeypatch
):
    """A stalled first booth broadcast must not block sibling booths or let an older
    room notice overwrite a concurrent replacement across the room."""
    registry: BoothRegistry = room_notice_world["registry"]
    conn_mgr: ConnectionManager = room_notice_world["conn_mgr"]
    es_id = room_notice_world["es_booth_id"]
    fr_id = room_notice_world["fr_booth_id"]
    hall_url = f"/api/rooms/{room_notice_world['hall_id']}/notices"

    alice, _ = await registry.join_participant(
        booth_id=es_id,
        display_name="Alice Interp",
        role=INTERPRETER,
        language="Spanish",
        channel_id=room_notice_world["es_path"],
    )
    bob, _ = await registry.join_participant(
        booth_id=fr_id,
        display_name="Bob Interp",
        role=INTERPRETER,
        language="French",
        channel_id=room_notice_world["fr_path"],
    )
    es_ws = MockWebSocket()
    fr_ws = MockWebSocket()
    conn_mgr.add(
        es_ws,
        Session(
            booth_id=es_id,
            participant_id=alice.participant_id,
            language="Spanish",
            channel_id=room_notice_world["es_path"],
            granted_role=INTERPRETER,
            display_name="Alice Interp",
        ),
    )
    conn_mgr.add(
        fr_ws,
        Session(
            booth_id=fr_id,
            participant_id=bob.participant_id,
            language="French",
            channel_id=room_notice_world["fr_path"],
            granted_role=INTERPRETER,
            display_name="Bob Interp",
        ),
    )

    real_broadcast = admin_router.broadcast_booth_state
    es_paused = asyncio.Event()
    fr_delivered_a = asyncio.Event()
    release_es = asyncio.Event()
    paused_once = False

    async def scripted_broadcast(booth_id: str, state: dict) -> None:
        nonlocal paused_once
        notice = state.get("coordinator_notice")
        if booth_id == es_id and not paused_once and isinstance(notice, dict) and notice.get("body") == "Notice A":
            paused_once = True
            es_paused.set()
            await release_es.wait()
        await real_broadcast(booth_id, state)
        if booth_id == fr_id and isinstance(notice, dict) and notice.get("body") == "Notice A":
            fr_delivered_a.set()

    monkeypatch.setattr(admin_router, "broadcast_booth_state", scripted_broadcast)

    cookies, headers = _csrf_auth(room_notice_world["tokens"]["coord"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        req_a = asyncio.create_task(http.post(hall_url, json={"body": "Notice A"}, cookies=cookies, headers=headers))
        await asyncio.wait_for(es_paused.wait(), timeout=2.0)
        # Sibling booth FR receives Notice A immediately even while ES's broadcast is paused.
        await asyncio.wait_for(fr_delivered_a.wait(), timeout=2.0)

        # Both booths were already mutated coherently before awaiting fan-out.
        es_mid = await registry.get_booth(es_id)
        fr_mid = await registry.get_booth(fr_id)
        assert es_mid is not None and es_mid["coordinator_notice"]["body"] == "Notice A"
        assert fr_mid is not None and fr_mid["coordinator_notice"]["body"] == "Notice A"

        # Concurrent replacement Notice B succeeds across all booths while Request A is still paused.
        res_b = await asyncio.wait_for(
            http.post(hall_url, json={"body": "Notice B"}, cookies=cookies, headers=headers),
            timeout=2.0,
        )
        assert res_b.status_code == 200
        assert res_b.json()["updated"] == 2

        release_es.set()
        res_a = await asyncio.wait_for(req_a, timeout=2.0)
        assert res_a.status_code == 200

    # Both booths retain coherent Notice B; resuming Request A never overwrites FR or regresses ES.
    es_final = await registry.get_booth(es_id)
    fr_final = await registry.get_booth(fr_id)
    assert es_final is not None and es_final["coordinator_notice"]["body"] == "Notice B"
    assert fr_final is not None and fr_final["coordinator_notice"]["body"] == "Notice B"
    assert es_ws.decoded()[-1]["state"]["coordinator_notice"]["body"] == "Notice B"
    assert fr_ws.decoded()[-1]["state"]["coordinator_notice"]["body"] == "Notice B"


@pytest.mark.anyio
async def test_room_notice_paused_first_broadcast_with_concurrent_clear_and_replacement(room_notice_world, monkeypatch):
    """A paused POST broadcast overlapped by DELETE keeps all booths cleared, and a paused
    DELETE broadcast overlapped by POST keeps all booths on the newer notice."""
    registry: BoothRegistry = room_notice_world["registry"]
    conn_mgr: ConnectionManager = room_notice_world["conn_mgr"]
    es_id = room_notice_world["es_booth_id"]
    fr_id = room_notice_world["fr_booth_id"]
    hall_url = f"/api/rooms/{room_notice_world['hall_id']}/notices"

    alice, _ = await registry.join_participant(
        booth_id=es_id,
        display_name="Alice Interp",
        role=INTERPRETER,
        language="Spanish",
        channel_id=room_notice_world["es_path"],
    )
    bob, _ = await registry.join_participant(
        booth_id=fr_id,
        display_name="Bob Interp",
        role=INTERPRETER,
        language="French",
        channel_id=room_notice_world["fr_path"],
    )
    es_ws = MockWebSocket()
    fr_ws = MockWebSocket()
    conn_mgr.add(
        es_ws,
        Session(
            booth_id=es_id,
            participant_id=alice.participant_id,
            language="Spanish",
            channel_id=room_notice_world["es_path"],
            granted_role=INTERPRETER,
            display_name="Alice Interp",
        ),
    )
    conn_mgr.add(
        fr_ws,
        Session(
            booth_id=fr_id,
            participant_id=bob.participant_id,
            language="French",
            channel_id=room_notice_world["fr_path"],
            granted_role=INTERPRETER,
            display_name="Bob Interp",
        ),
    )

    real_broadcast = admin_router.broadcast_booth_state
    pause_post_es = asyncio.Event()
    release_post_es = asyncio.Event()
    pause_clear_es = asyncio.Event()
    release_clear_es = asyncio.Event()
    paused_post = False
    paused_clear = False

    async def scripted_broadcast(booth_id: str, state: dict) -> None:
        nonlocal paused_post, paused_clear
        notice = state.get("coordinator_notice")
        if booth_id == es_id and not paused_post and isinstance(notice, dict) and notice.get("body") == "Temp A":
            paused_post = True
            pause_post_es.set()
            await release_post_es.wait()
        elif booth_id == es_id and not paused_clear and notice is None and paused_post:
            paused_clear = True
            pause_clear_es.set()
            await release_clear_es.wait()
        await real_broadcast(booth_id, state)

    monkeypatch.setattr(admin_router, "broadcast_booth_state", scripted_broadcast)

    cookies, headers = _csrf_auth(room_notice_world["tokens"]["coord"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        # 1. Pause POST("Temp A") on ES, concurrently DELETE both booths, then resume POST.
        post_task = asyncio.create_task(http.post(hall_url, json={"body": "Temp A"}, cookies=cookies, headers=headers))
        await asyncio.wait_for(pause_post_es.wait(), timeout=2.0)

        es_state = await registry.get_booth(es_id)
        fr_state = await registry.get_booth(fr_id)
        assert es_state is not None and fr_state is not None
        captured_ids = {
            es_id: es_state["coordinator_notice"]["notice_id"],
            fr_id: fr_state["coordinator_notice"]["notice_id"],
        }

        clear_task = asyncio.create_task(
            http.request("DELETE", hall_url, json={"notice_ids": captured_ids}, cookies=cookies, headers=headers)
        )
        await asyncio.wait_for(pause_clear_es.wait(), timeout=2.0)

        # While DELETE is paused on ES, both booths are cleared coherently on the server.
        es_cleared = await registry.get_booth(es_id)
        fr_cleared = await registry.get_booth(fr_id)
        assert es_cleared is not None and es_cleared["coordinator_notice"] is None
        assert fr_cleared is not None and fr_cleared["coordinator_notice"] is None

        # 2. While DELETE is still paused on ES, POST("Final Notice") replaces both booths coherently.
        final_res = await asyncio.wait_for(
            http.post(hall_url, json={"body": "Final Notice"}, cookies=cookies, headers=headers),
            timeout=2.0,
        )
        assert final_res.status_code == 200
        assert final_res.json()["updated"] == 2

        release_post_es.set()
        release_clear_es.set()
        res_post, res_clear = await asyncio.wait_for(asyncio.gather(post_task, clear_task), timeout=2.0)
        assert res_post.status_code == 200
        assert res_clear.status_code == 200
        assert res_clear.json()["cleared"] == 2

    es_final = await registry.get_booth(es_id)
    fr_final = await registry.get_booth(fr_id)
    assert es_final is not None and es_final["coordinator_notice"]["body"] == "Final Notice"
    assert fr_final is not None and fr_final["coordinator_notice"]["body"] == "Final Notice"
    assert es_ws.decoded()[-1]["state"]["coordinator_notice"]["body"] == "Final Notice"
    assert fr_ws.decoded()[-1]["state"]["coordinator_notice"]["body"] == "Final Notice"


@pytest.mark.anyio
async def test_room_notice_slow_socket_does_not_block_other_sockets_or_booths_and_bounds_request(
    room_notice_world, monkeypatch
):
    """A permanently stalled WebSocket on one booth must not prevent healthy sockets on the
    same booth or other booths from receiving the notice, and the HTTP request stays bounded."""
    registry: BoothRegistry = room_notice_world["registry"]
    conn_mgr: ConnectionManager = room_notice_world["conn_mgr"]
    conn_mgr.send_timeout_seconds = 0.05
    monkeypatch.setattr(admin_router, "ROOM_NOTICE_BROADCAST_TIMEOUT_SECONDS", 0.25)

    es_id = room_notice_world["es_booth_id"]
    fr_id = room_notice_world["fr_booth_id"]
    hall_url = f"/api/rooms/{room_notice_world['hall_id']}/notices"

    alice, _ = await registry.join_participant(
        booth_id=es_id,
        display_name="Alice Interp",
        role=INTERPRETER,
        language="Spanish",
        channel_id=room_notice_world["es_path"],
    )
    bob, _ = await registry.join_participant(
        booth_id=fr_id,
        display_name="Bob Interp",
        role=INTERPRETER,
        language="French",
        channel_id=room_notice_world["fr_path"],
    )

    class StalledWebSocket(MockWebSocket):
        async def send_text(self, data: str) -> None:
            await asyncio.Event().wait()

    slow_ws = StalledWebSocket()
    fast_es_ws = MockWebSocket()
    fast_fr_ws = MockWebSocket()
    conn_mgr.add(
        slow_ws,
        Session(
            booth_id=es_id,
            participant_id=None,
            language="Spanish",
            channel_id=room_notice_world["es_path"],
            granted_role=ROOM_COORDINATOR,
            display_name="Slow Observer",
        ),
    )
    conn_mgr.add(
        fast_es_ws,
        Session(
            booth_id=es_id,
            participant_id=alice.participant_id,
            language="Spanish",
            channel_id=room_notice_world["es_path"],
            granted_role=INTERPRETER,
            display_name="Alice Interp",
        ),
    )
    conn_mgr.add(
        fast_fr_ws,
        Session(
            booth_id=fr_id,
            participant_id=bob.participant_id,
            language="French",
            channel_id=room_notice_world["fr_path"],
            granted_role=INTERPRETER,
            display_name="Bob Interp",
        ),
    )

    cookies, headers = _csrf_auth(room_notice_world["tokens"]["coord"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        res = await asyncio.wait_for(
            http.post(hall_url, json={"body": "Urgent room update"}, cookies=cookies, headers=headers),
            timeout=1.0,
        )

    assert res.status_code == 200
    assert res.json()["updated"] == 2
    assert res.json()["total"] == 2
    assert fast_es_ws.decoded()[-1]["state"]["coordinator_notice"]["body"] == "Urgent room update"
    assert fast_fr_ws.decoded()[-1]["state"]["coordinator_notice"]["body"] == "Urgent room update"
    assert conn_mgr.get_session(slow_ws) is None
    await asyncio.sleep(0)
    assert slow_ws.closed_with == (1011, "Slow consumer timeout")
    assert conn_mgr.get_session(fast_es_ws) is not None
    assert conn_mgr.get_session(fast_fr_ws) is not None


@pytest.mark.anyio
async def test_room_notice_batch_prevalidates_targets_before_mutating_any_booth():
    """An invalid target booth ID must not leave earlier booths in the room half-updated."""
    registry = BoothRegistry()
    with pytest.raises(ValueError):
        await registry.send_room_coordinator_notice(
            [
                ("summit-1-es", "Spanish", "summit/1/es"),
                ("summit-1-floor", "Floor", "summit/1/floor"),
            ],
            ROOM_COORDINATOR,
            "Ops Lead",
            "Standby",
        )
    assert await registry.get_booth("summit-1-es") is None
