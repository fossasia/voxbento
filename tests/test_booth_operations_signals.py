from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect

from portal.booth_state import (
    ALERT_NOTE_MAX_LENGTH,
    ALERT_REASONS,
    COORDINATOR_NOTICE_MAX_LENGTH,
    BoothRegistry,
)
from portal.roles import ADMIN, EVENT_OWNER, INTERPRETER, ROOM_COORDINATOR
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

    async def send_text(self, data: str) -> None:
        self.sent_messages.append(data)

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
