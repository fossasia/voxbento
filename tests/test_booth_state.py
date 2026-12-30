from __future__ import annotations

import asyncio
import inspect
import json

import pytest

from portal.auth import booth_session_key, create_participant_token, create_token, create_user_token, decode_token
from portal.booth_state import BoothBusyError, BoothRegistry
from portal.websockets.booth_protocol import BOOTH_HANDLERS


async def join(registry, name, role="interpreter"):
    participant, _ = await registry.join_participant(
        booth_id="hall-1-fr",
        display_name=name,
        role=role,
        language="French",
        channel_id="hall-1-fr-audio",
    )
    return participant


async def join_identity(registry, name, role="interpreter", booth_id="pycon2026-1-en"):
    """Join helper using a booth ID that follows the new identity scheme."""
    participant, _ = await registry.join_participant(
        booth_id=booth_id,
        display_name=name,
        role=role,
        language="English",
        channel_id=f"{booth_id}-audio",
    )
    return participant


@pytest.mark.anyio
async def test_first_interpreter_becomes_active():
    registry = BoothRegistry()
    interpreter = await join(registry, "Interpreter A")

    state = await registry.snapshot("hall-1-fr", "French", "hall-1-fr-audio")

    assert state["active_interpreter_id"] == interpreter.participant_id


@pytest.mark.anyio
async def test_active_interpreter_can_pass_relay_and_old_publisher_is_cleared():
    registry = BoothRegistry()
    interpreter_a = await join(registry, "Interpreter A")
    interpreter_b = await join(registry, "Interpreter B")
    await registry.update_participant_state(
        "hall-1-fr",
        interpreter_a.participant_id,
        "French",
        "hall-1-fr-audio",
        mic_active=True,
        ingest_connected=True,
    )

    state = await registry.set_active_interpreter(
        "hall-1-fr",
        interpreter_a.participant_id,
        interpreter_b.participant_id,
        "French",
        "hall-1-fr-audio",
    )

    participants = {p["participant_id"]: p for p in state["participants"]}
    assert state["active_interpreter_id"] == interpreter_b.participant_id
    assert state["ingest_status"] == "disconnected"
    assert participants[interpreter_a.participant_id]["mic_active"] is False
    assert participants[interpreter_a.participant_id]["ingest_connected"] is False


@pytest.mark.anyio
async def test_locking_broadcast_stops_active_publisher():
    """Mission Control 'Stop' (lock) must force the active publisher offline."""
    registry = BoothRegistry()
    interpreter = await join(registry, "Interpreter A")
    await registry.set_broadcast_unlocked("hall-1-fr", True, "French", "hall-1-fr-audio")
    await registry.update_participant_state(
        "hall-1-fr",
        interpreter.participant_id,
        "French",
        "hall-1-fr-audio",
        mic_active=True,
        ingest_connected=True,
    )

    state = await registry.set_broadcast_unlocked("hall-1-fr", False, "French", "hall-1-fr-audio")

    participants = {p["participant_id"]: p for p in state["participants"]}
    assert state["broadcast_unlocked"] is False
    assert state["ingest_status"] == "disconnected"
    assert participants[interpreter.participant_id]["mic_active"] is False
    assert participants[interpreter.participant_id]["ingest_connected"] is False


@pytest.mark.anyio
async def test_standby_interpreter_cannot_reassign_another_interpreter():
    registry = BoothRegistry()
    await join(registry, "Interpreter A")
    interpreter_b = await join(registry, "Interpreter B")
    interpreter_c = await join(registry, "Interpreter C")

    with pytest.raises(PermissionError):
        await registry.set_active_interpreter(
            "hall-1-fr",
            interpreter_b.participant_id,
            interpreter_c.participant_id,
            "French",
            "hall-1-fr-audio",
        )


@pytest.mark.anyio
async def test_standby_interpreter_cannot_make_themselves_active():
    """A passive interpreter naming themselves must not take the mic from whoever is live."""
    registry = BoothRegistry()
    interpreter_a = await join(registry, "Interpreter A")
    interpreter_b = await join(registry, "Interpreter B")
    await registry.update_participant_state(
        "hall-1-fr",
        interpreter_a.participant_id,
        "French",
        "hall-1-fr-audio",
        mic_active=True,
        ingest_connected=True,
    )

    with pytest.raises(PermissionError):
        await registry.set_active_interpreter(
            "hall-1-fr",
            interpreter_b.participant_id,
            interpreter_b.participant_id,
            "French",
            "hall-1-fr-audio",
        )

    state = await registry.snapshot("hall-1-fr", "French", "hall-1-fr-audio")
    participants = {p["participant_id"]: p for p in state["participants"]}
    assert state["active_interpreter_id"] == interpreter_a.participant_id
    assert state["ingest_status"] == "connected"
    assert participants[interpreter_a.participant_id]["mic_active"] is True


@pytest.mark.anyio
async def test_standby_interpreter_cannot_mark_ingest_connected():
    registry = BoothRegistry()
    await join(registry, "Interpreter A")
    interpreter_b = await join(registry, "Interpreter B")

    with pytest.raises(PermissionError):
        await registry.update_participant_state(
            "hall-1-fr",
            interpreter_b.participant_id,
            "French",
            "hall-1-fr-audio",
            mic_active=True,
            ingest_connected=True,
        )


@pytest.mark.anyio
async def test_update_state_rejects_non_boolean_flag():
    registry = BoothRegistry()
    interpreter = await join(registry, "Interpreter A")

    # A truthy non-boolean (e.g. 1 or "true") must not slip past the publisher checks.
    with pytest.raises(ValueError):
        await registry.update_participant_state(
            "hall-1-fr",
            interpreter.participant_id,
            "French",
            "hall-1-fr-audio",
            mic_active=1,
        )


@pytest.mark.anyio
async def test_coordinator_can_assign_active_interpreter():
    registry = BoothRegistry()
    await join(registry, "Interpreter A")
    interpreter_b = await join(registry, "Interpreter B")
    coordinator = await join(registry, "Coordinator", role="room_coordinator")

    state = await registry.set_active_interpreter(
        "hall-1-fr",
        coordinator.participant_id,
        interpreter_b.participant_id,
        "French",
        "hall-1-fr-audio",
    )

    assert state["active_interpreter_id"] == interpreter_b.participant_id


# ── Booth identity scheme tests ───────────────────────────────────────────────


@pytest.mark.anyio
async def test_create_booth_sets_identity_fields():
    registry = BoothRegistry()
    state = await registry.create_booth(
        room_id=1,
        event_slug="pycon2026",
        language_code="en",
        language="English",
    )

    assert state["booth_id"] == "pycon2026-1-en"
    assert state["event_slug"] == "pycon2026"
    assert state["language_code"] == "en"
    assert state["instance"] == "primary"
    assert state["mediamtx_path"] == "pycon2026/1/en"
    assert state["channel_id"] == "pycon2026/1/en"
    assert state["room_id"] == 1


@pytest.mark.anyio
async def test_create_booth_custom_channel_and_instance():
    registry = BoothRegistry()
    state = await registry.create_booth(
        room_id=1,
        event_slug="fossasia2026",
        language_code="fr",
        language="French",
        channel_id="custom-channel",
        instance="backup",
    )

    assert state["booth_id"] == "fossasia2026-1-fr"
    assert state["instance"] == "backup"
    assert state["channel_id"] == "custom-channel"
    assert state["mediamtx_path"] == "fossasia2026/1/fr"


@pytest.mark.anyio
async def test_create_booth_rejects_duplicate():
    registry = BoothRegistry()
    await registry.create_booth(
        room_id=1,
        event_slug="pycon2026",
        language_code="en",
        language="English",
    )

    with pytest.raises(ValueError, match="already exists"):
        await registry.create_booth(
            room_id=1,
            event_slug="pycon2026",
            language_code="en",
            language="English",
        )


@pytest.mark.anyio
async def test_create_booth_rejects_invalid_slug():
    registry = BoothRegistry()

    with pytest.raises(ValueError):
        await registry.create_booth(
            room_id=1,
            event_slug="--bad--",
            language_code="en",
            language="English",
        )


@pytest.mark.anyio
async def test_create_booth_rejects_invalid_language_code():
    registry = BoothRegistry()

    with pytest.raises(ValueError):
        await registry.create_booth(
            room_id=1,
            event_slug="pycon2026",
            language_code="xyz",
            language="English",
        )


@pytest.mark.anyio
async def test_get_or_create_parses_identity_from_booth_id():
    """When a booth is auto-created via snapshot with a valid ID, it should
    have identity fields populated."""
    registry = BoothRegistry()
    state = await registry.snapshot("pycon2026-1-en", "English", "pycon2026-1-en-audio")

    assert state["event_slug"] == "pycon2026"
    assert state["language_code"] == "en"
    assert state["mediamtx_path"] == "pycon2026/1/en"


@pytest.mark.anyio
async def test_get_or_create_handles_legacy_booth_id():
    """Legacy free-form booth IDs that don't match the identity scheme
    should still work with empty identity fields."""
    registry = BoothRegistry()
    state = await registry.snapshot("hall-1-fr", "French", "hall-1-fr-audio")

    assert state["booth_id"] == "hall-1-fr"
    # 'fr' is a valid ISO 639-1 code, so it should parse
    assert state["event_slug"] == "hall"
    assert state["language_code"] == "fr"


@pytest.mark.anyio
async def test_identity_booth_join_and_snapshot():
    """Full flow: create booth via identity, join, verify snapshot."""
    registry = BoothRegistry()
    await registry.create_booth(
        room_id=1,
        event_slug="pycon2026",
        language_code="de",
        language="German",
    )

    participant = await join_identity(
        registry,
        "Interpreter A",
        booth_id="pycon2026-1-de",
    )
    state = await registry.snapshot("pycon2026-1-de", "German", "pycon2026-de-audio")

    assert state["active_interpreter_id"] == participant.participant_id
    assert state["event_slug"] == "pycon2026"
    assert state["language_code"] == "de"
    assert len(state["participants"]) == 1


# ── Event and room field tests ────────────────────────────────────────────────


@pytest.mark.anyio
async def test_create_booth_with_room_id():
    registry = BoothRegistry()
    state = await registry.create_booth(
        room_id=42,
        event_slug="pycon2026",
        language_code="en",
        language="English",
    )

    assert state["room_id"] == 42
    assert state["event_slug"] == "pycon2026"
    assert state["channel_id"] == "pycon2026/42/en"


@pytest.mark.anyio
async def test_create_booth_room_id_defaults_to_none():
    registry = BoothRegistry()
    state = await registry.create_booth(
        room_id=1,
        event_slug="fossasia2026",
        language_code="fr",
        language="French",
    )

    assert state["room_id"] == 1


@pytest.mark.anyio
async def test_channel_id_defaults_to_mediamtx_path():
    """When no explicit channel_id is given, it should equal the MediaMTX path."""
    registry = BoothRegistry()
    state = await registry.create_booth(
        room_id=1,
        event_slug="pycon2026",
        language_code="de",
        language="German",
    )

    assert state["channel_id"] == "pycon2026/1/de"
    assert state["channel_id"] == state["mediamtx_path"]


@pytest.mark.anyio
async def test_channel_id_explicit_overrides_default():
    """An explicit channel_id should override the mediamtx_path default."""
    registry = BoothRegistry()
    state = await registry.create_booth(
        room_id=1,
        event_slug="pycon2026",
        language_code="es",
        language="Spanish",
        channel_id="custom-channel",
    )

    assert state["channel_id"] == "custom-channel"
    assert state["mediamtx_path"] == "pycon2026/1/es"


@pytest.mark.anyio
async def test_snapshot_passes_room_id_on_creation():
    """room_id passed via snapshot should be stored on initial booth creation."""
    registry = BoothRegistry()
    state = await registry.snapshot("pycon2026-1-en", "English", "pycon2026/en", room_id=7)

    assert state["room_id"] == 7
    assert state["event_slug"] == "pycon2026"


@pytest.mark.anyio
async def test_snapshot_room_id_immutable_after_creation():
    """room_id from a later snapshot call must not overwrite the original."""
    registry = BoothRegistry()
    await registry.snapshot("pycon2026-1-en", "English", "pycon2026/en", room_id=7)
    state = await registry.snapshot("pycon2026-1-en", "English", "pycon2026/en", room_id=99)

    assert state["room_id"] == 7


@pytest.mark.anyio
async def test_join_participant_passes_room_id():
    """room_id passed via join_participant creates the booth with that room."""
    registry = BoothRegistry()
    _, state = await registry.join_participant(
        booth_id="pycon2026-1-en",
        display_name="Interpreter A",
        role="interpreter",
        language="English",
        channel_id="pycon2026/en",
        room_id=15,
    )

    assert state["room_id"] == 15


@pytest.mark.anyio
async def test_legacy_booth_has_no_room_id():
    """Legacy booths auto-created without room_id should default to None."""
    registry = BoothRegistry()
    state = await registry.snapshot("hall-1-fr", "French", "hall-1-fr-audio")

    assert state["room_id"] == 1


@pytest.mark.anyio
async def test_as_public_dict_includes_room_id():
    """as_public_dict must always include room_id in serialized output."""
    registry = BoothRegistry()
    state = await registry.create_booth(
        event_slug="pycon2026",
        language_code="ja",
        language="Japanese",
        room_id=100,
    )

    assert "room_id" in state
    assert state["room_id"] == 100


# ── Layer 1: active-interpreter enforcement tests ─────────────────────────────


@pytest.mark.anyio
async def test_coordinator_cannot_set_mic_active_when_not_active():
    """A non-active coordinator must not mark mic active (active-interpreter guard)."""
    registry = BoothRegistry()
    await join(registry, "Interpreter A")  # becomes active
    coordinator = await join(registry, "Coordinator", role="room_coordinator")

    with pytest.raises(PermissionError, match="active interpreter"):
        await registry.update_participant_state(
            "hall-1-fr",
            coordinator.participant_id,
            "French",
            "hall-1-fr-audio",
            mic_active=True,
        )


@pytest.mark.anyio
async def test_room_coordinator_cannot_set_ingest_connected_when_not_active():
    """A non-active coordinator must not mark ingest connected (active-interpreter guard)."""
    registry = BoothRegistry()
    await join(registry, "Interpreter A")  # becomes active
    coordinator = await join(registry, "Coordinator", role="room_coordinator")

    with pytest.raises(PermissionError, match="active interpreter"):
        await registry.update_participant_state(
            "hall-1-fr",
            coordinator.participant_id,
            "French",
            "hall-1-fr-audio",
            ingest_connected=True,
        )


@pytest.mark.anyio
async def test_check_publish_permission_active_interpreter_passes():
    """Active interpreter passes the publish permission check."""
    registry = BoothRegistry()
    interpreter = await join(registry, "Interpreter A")

    # Should not raise
    await registry.check_publish_permission(
        "hall-1-fr",
        interpreter.participant_id,
        "French",
        "hall-1-fr-audio",
    )


@pytest.mark.anyio
async def test_check_publish_permission_standby_interpreter_rejected():
    """Standby interpreter fails the publish permission check."""
    registry = BoothRegistry()
    await join(registry, "Interpreter A")
    interpreter_b = await join(registry, "Interpreter B")

    with pytest.raises(PermissionError, match="active interpreter"):
        await registry.check_publish_permission(
            "hall-1-fr",
            interpreter_b.participant_id,
            "French",
            "hall-1-fr-audio",
        )


@pytest.mark.anyio
async def test_check_publish_permission_active_coordinator_passes():
    """An active coordinator (BOOTH_GO_LIVE permission) passes the publish check."""
    registry = BoothRegistry()
    coordinator = await join(registry, "Coordinator", role="room_coordinator")
    # Coordinator is auto-assigned active on first join
    await registry.check_publish_permission(
        "hall-1-fr",
        coordinator.participant_id,
        "French",
        "hall-1-fr-audio",
    )  # must not raise


@pytest.mark.anyio
async def test_check_publish_permission_standby_coordinator_rejected():
    """A non-active coordinator fails the publish check (active-interpreter guard)."""
    registry = BoothRegistry()
    await join(registry, "Interpreter A")  # becomes active
    coordinator = await join(registry, "Coordinator", role="room_coordinator")

    with pytest.raises(PermissionError, match="active interpreter"):
        await registry.check_publish_permission(
            "hall-1-fr",
            coordinator.participant_id,
            "French",
            "hall-1-fr-audio",
        )


@pytest.mark.anyio
async def test_check_publish_permission_unknown_participant():
    """Unknown participant_id raises ValueError."""
    registry = BoothRegistry()
    await join(registry, "Interpreter A")

    with pytest.raises(ValueError, match="does not exist"):
        await registry.check_publish_permission(
            "hall-1-fr",
            "unknown-id",
            "French",
            "hall-1-fr-audio",
        )


@pytest.mark.anyio
async def test_active_interpreter_can_turn_off_mic():
    """Active interpreter can set mic_active=False (non-publisher state)."""
    registry = BoothRegistry()
    interpreter = await join(registry, "Interpreter A")

    await registry.update_participant_state(
        "hall-1-fr",
        interpreter.participant_id,
        "French",
        "hall-1-fr-audio",
        mic_active=True,
    )
    state = await registry.update_participant_state(
        "hall-1-fr",
        interpreter.participant_id,
        "French",
        "hall-1-fr-audio",
        mic_active=False,
    )

    participants = {p["participant_id"]: p for p in state["participants"]}
    assert participants[interpreter.participant_id]["mic_active"] is False


# ── Booth listing tests ───────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_list_booths_for_event_returns_matching():
    registry = BoothRegistry()
    await registry.create_booth(room_id=1, event_slug="pycon2026", language_code="en", language="English")
    await registry.create_booth(room_id=1, event_slug="pycon2026", language_code="fr", language="French")
    await registry.create_booth(room_id=1, event_slug="fossasia", language_code="en", language="English")

    result = await registry.list_booths_for_event("pycon2026")

    assert len(result) == 2
    slugs = {b["language_code"] for b in result}
    assert slugs == {"en", "fr"}


@pytest.mark.anyio
async def test_list_booths_for_event_empty():
    registry = BoothRegistry()
    await registry.create_booth(room_id=1, event_slug="pycon2026", language_code="en", language="English")

    result = await registry.list_booths_for_event("nonexistent")

    assert result == []


# ── Namespace isolation (get_booth / get_booth_for_event / validate_booth_event) ──


@pytest.mark.anyio
async def test_get_booth_returns_existing():
    registry = BoothRegistry()
    await registry.create_booth(room_id=1, event_slug="pycon2026", language_code="en", language="English")
    result = await registry.get_booth("pycon2026-1-en")
    assert result is not None
    assert result["booth_id"] == "pycon2026-1-en"


@pytest.mark.anyio
async def test_get_booth_returns_none_for_missing():
    registry = BoothRegistry()
    result = await registry.get_booth("nonexistent-booth")
    assert result is None


@pytest.mark.anyio
async def test_get_booth_for_event_returns_matching():
    registry = BoothRegistry()
    await registry.create_booth(room_id=1, event_slug="pycon2026", language_code="fr", language="French")
    result = await registry.get_booth_for_event("pycon2026", 1, "fr")
    assert result is not None
    assert result["booth_id"] == "pycon2026-1-fr"
    assert result["event_slug"] == "pycon2026"
    assert result["language_code"] == "fr"


@pytest.mark.anyio
async def test_get_booth_for_event_returns_none_wrong_event():
    registry = BoothRegistry()
    await registry.create_booth(room_id=1, event_slug="pycon2026", language_code="en", language="English")
    result = await registry.get_booth_for_event("fossasia", 1, "en")
    assert result is None


@pytest.mark.anyio
async def test_get_booth_for_event_returns_none_wrong_language():
    registry = BoothRegistry()
    await registry.create_booth(room_id=1, event_slug="pycon2026", language_code="en", language="English")
    result = await registry.get_booth_for_event("pycon2026", 1, "de")
    assert result is None


@pytest.mark.anyio
async def test_validate_booth_event_passes_for_correct_event():
    registry = BoothRegistry()
    # Should not raise
    await registry.validate_booth_event("pycon2026-1-en", "pycon2026")


@pytest.mark.anyio
async def test_validate_booth_event_rejects_wrong_event():
    registry = BoothRegistry()
    with pytest.raises(PermissionError, match="does not belong"):
        await registry.validate_booth_event("pycon2026-1-en", "fossasia")


@pytest.mark.anyio
async def test_validate_booth_event_rejects_malformed_id():
    registry = BoothRegistry()
    with pytest.raises(PermissionError, match="does not belong"):
        await registry.validate_booth_event("bad", "pycon2026")


@pytest.mark.anyio
async def test_cross_event_isolation_booths_invisible():
    """Booths from event A must not appear in event B listings."""
    registry = BoothRegistry()
    await registry.create_booth(room_id=1, event_slug="eventa", language_code="en", language="English")
    await registry.create_booth(room_id=1, event_slug="eventa", language_code="fr", language="French")
    await registry.create_booth(room_id=1, event_slug="eventb", language_code="de", language="German")

    a_booths = await registry.list_booths_for_event("eventa")
    b_booths = await registry.list_booths_for_event("eventb")

    assert len(a_booths) == 2
    assert len(b_booths) == 1
    assert all(b["event_slug"] == "eventa" for b in a_booths)
    assert all(b["event_slug"] == "eventb" for b in b_booths)

    # get_booth_for_event also isolates
    assert await registry.get_booth_for_event("eventa", 1, "de") is None
    assert await registry.get_booth_for_event("eventb", 1, "en") is None
    assert (await registry.get_booth_for_event("eventb", 1, "de"))["booth_id"] == "eventb-1-de"


@pytest.mark.anyio
async def test_cross_event_participants_isolated():
    """Participants in event A booth must not appear in event B booth."""
    registry = BoothRegistry()
    await registry.create_booth(room_id=1, event_slug="eventa", language_code="en", language="English")
    await registry.create_booth(room_id=1, event_slug="eventb", language_code="en", language="English")

    await registry.join_participant(
        booth_id="eventa-1-en",
        display_name="Alice",
        role="interpreter",
        language="English",
        channel_id="eventa/en",
    )

    a_state = await registry.get_booth("eventa-1-en")
    b_state = await registry.get_booth("eventb-1-en")
    assert len(a_state["participants"]) == 1
    assert len(b_state["participants"]) == 0


# ── Handoff recovery ─────────────────────────────────────────────────────────

BOOTH = ("hall-1-fr", "French", "hall-1-fr-audio")


@pytest.mark.anyio
async def test_handoff_can_start_after_a_reassignment():
    registry = BoothRegistry()
    interpreter_a = await join(registry, "Interpreter A")
    interpreter_b = await join(registry, "Interpreter B")
    await registry.set_active_interpreter(
        BOOTH[0], interpreter_a.participant_id, interpreter_b.participant_id, *BOOTH[1:]
    )

    state = await registry.initiate_handoff(BOOTH[0], interpreter_b.participant_id, *BOOTH[1:])

    assert state["handoff_state"] == "offered"


@pytest.mark.anyio
async def test_a_reassignment_clears_a_handoff_in_progress():
    registry = BoothRegistry()
    interpreter_a = await join(registry, "Interpreter A")
    interpreter_b = await join(registry, "Interpreter B")
    coordinator = await join(registry, "Coordinator", role="room_coordinator")
    await registry.initiate_handoff(BOOTH[0], interpreter_a.participant_id, *BOOTH[1:])

    state = await registry.set_active_interpreter(
        BOOTH[0], coordinator.participant_id, interpreter_b.participant_id, *BOOTH[1:]
    )

    assert state["handoff_state"] == "idle"
    assert state["handoff_initiator_id"] is None


@pytest.mark.anyio
async def test_handoff_can_start_after_the_active_interpreter_leaves():
    registry = BoothRegistry()
    interpreter_a = await join(registry, "Interpreter A")
    await join(registry, "Interpreter B")
    await join(registry, "Interpreter C")
    state = await registry.leave_participant(BOOTH[0], interpreter_a.participant_id, *BOOTH[1:])

    state = await registry.initiate_handoff(BOOTH[0], state["active_interpreter_id"], *BOOTH[1:])

    assert state["handoff_state"] == "offered"


@pytest.mark.anyio
async def test_mic_is_not_handed_to_an_initiator_who_left():
    registry = BoothRegistry()
    active = await join(registry, "Interpreter A")
    passive = await join(registry, "Interpreter B")
    await registry.initiate_handoff(BOOTH[0], passive.participant_id, *BOOTH[1:])

    state = await registry.leave_participant(BOOTH[0], passive.participant_id, *BOOTH[1:])

    assert state["handoff_state"] == "idle"
    with pytest.raises(ValueError, match="No handoff is in progress"):
        await registry.accept_handoff(BOOTH[0], active.participant_id, *BOOTH[1:])
    state = await registry.snapshot(*BOOTH)
    assert state["active_interpreter_id"] == active.participant_id


@pytest.mark.anyio
async def test_support_cannot_take_over_an_offered_mic():
    registry = BoothRegistry()
    active = await join(registry, "Interpreter A")
    await join(registry, "Interpreter B")
    support = await join(registry, "Support", role="support")
    await registry.initiate_handoff("hall-1-fr", active.participant_id, "French", "hall-1-fr-audio")

    with pytest.raises(PermissionError, match="take over the mic"):
        await registry.accept_handoff("hall-1-fr", support.participant_id, "French", "hall-1-fr-audio")

    state = await registry.snapshot("hall-1-fr", "French", "hall-1-fr-audio")
    assert state["active_interpreter_id"] == active.participant_id
    assert state["handoff_state"] == "offered"


@pytest.mark.anyio
async def test_an_interpreter_can_still_take_over_an_offered_mic():
    registry = BoothRegistry()
    active = await join(registry, "Interpreter A")
    passive = await join(registry, "Interpreter B")
    await registry.initiate_handoff("hall-1-fr", active.participant_id, "French", "hall-1-fr-audio")

    state = await registry.accept_handoff("hall-1-fr", passive.participant_id, "French", "hall-1-fr-audio")

    assert state["active_interpreter_id"] == passive.participant_id


# ── Ingest status on leave ───────────────────────────────────────────────────


async def go_live(registry, participant):
    return await registry.update_participant_state(
        BOOTH[0], participant.participant_id, *BOOTH[1:], mic_active=True, ingest_connected=True
    )


@pytest.mark.anyio
async def test_booth_is_not_live_after_the_publishing_interpreter_leaves():
    registry = BoothRegistry()
    active = await join(registry, "Interpreter A")
    passive = await join(registry, "Interpreter B")
    await go_live(registry, active)

    state = await registry.leave_participant(BOOTH[0], active.participant_id, *BOOTH[1:])

    assert state["active_interpreter_id"] == passive.participant_id
    assert state["ingest_status"] == "disconnected"


@pytest.mark.anyio
async def test_booth_stays_live_when_a_passive_interpreter_leaves():
    registry = BoothRegistry()
    active = await join(registry, "Interpreter A")
    passive = await join(registry, "Interpreter B")
    await go_live(registry, active)

    state = await registry.leave_participant(BOOTH[0], passive.participant_id, *BOOTH[1:])

    assert state["active_interpreter_id"] == active.participant_id
    assert state["ingest_status"] == "connected"


@pytest.mark.anyio
async def test_booth_is_not_live_after_the_last_publisher_leaves():
    registry = BoothRegistry()
    active = await join(registry, "Interpreter A")
    await go_live(registry, active)

    state = await registry.leave_participant(BOOTH[0], active.participant_id, *BOOTH[1:])

    assert state["participants"] == []
    assert state["ingest_status"] == "disconnected"


@pytest.mark.anyio
async def test_who_joined_a_participant_stays_on_the_server():
    registry = BoothRegistry()

    _, state = await registry.join_participant(
        booth_id="hall-1-fr",
        display_name="A",
        role="interpreter",
        language="French",
        channel_id="c",
        joined_by="user:7",
    )

    [participant] = state["participants"]
    assert "joined_by" not in participant
    assert "user:7" not in repr(registry.get_booth_sync("hall-1-fr"))


@pytest.mark.anyio
async def test_only_the_session_that_joined_the_live_participant_can_stop_live():
    registry = BoothRegistry()
    assert await registry.can_stop_live("hall-1-fr", set())

    for name, key in (("Live", "user:1"), ("Standby", "user:2")):
        await registry.join_participant(
            booth_id="hall-1-fr",
            display_name=name,
            role="interpreter",
            language="French",
            channel_id="c",
            joined_by=key,
        )

    assert await registry.can_stop_live("hall-1-fr", {"user:1"})
    assert await registry.can_stop_live("hall-1-fr", {"invite:x", "user:1"})
    assert not await registry.can_stop_live("hall-1-fr", {"user:2"})
    assert not await registry.can_stop_live("hall-1-fr", set())


@pytest.mark.anyio
async def test_a_live_participant_without_a_session_key_matches_no_caller():
    registry = BoothRegistry()
    await join(registry, "Joined without a session key")

    assert not await registry.can_stop_live("hall-1-fr", set())


def test_booth_session_key_tells_users_and_invite_visits_apart():
    def invite():
        return decode_token(
            create_participant_token(booth_id=1, role="interpreter", event_slug="hall", room_id=1, language_code="fr")
        )

    first, second = invite(), invite()

    assert booth_session_key(decode_token(create_user_token(user_id=7, email="a@example.com"))) == "user:7"
    assert booth_session_key(first) == f"invite:{first['sub']}"
    assert booth_session_key(first) != booth_session_key(second)
    assert booth_session_key(decode_token(create_token())) is None
    assert booth_session_key({"sub": "x", "kind": "listener"}) is None
    assert booth_session_key(None) is None


async def _recorded_events(registry):
    events = []

    async def record(event):
        events.append(event)

    registry.subscribe(record)
    return events


@pytest.mark.anyio
async def test_mutators_publish_one_event_each_and_failures_publish_nothing():
    registry = BoothRegistry()
    events = await _recorded_events(registry)
    active = await join(registry, "Active")
    backup = await join(registry, "Backup")
    await registry.drain()
    assert len(events) == 2

    await registry.set_active_interpreter("hall-1-fr", active.participant_id, backup.participant_id, "French", "c")
    await registry.drain()
    assert len(events) == 3
    assert events[-1].state["active_interpreter_id"] == backup.participant_id

    with pytest.raises(PermissionError):
        await registry.set_active_interpreter("hall-1-fr", active.participant_id, active.participant_id, "French", "c")
    with pytest.raises(ValueError):
        await registry.add_chat_message("hall-1-fr", active.participant_id, "  ", "French", "c")
    await registry.drain()
    assert len(events) == 3

    message, _ = await registry.add_chat_message("hall-1-fr", active.participant_id, "hi", "French", "c")
    await registry.drain()
    assert len(events) == 4
    assert events[-1].chat_message == message


@pytest.mark.anyio
async def test_events_are_delivered_in_commit_order():
    registry = BoothRegistry()
    events = await _recorded_events(registry)
    ana = await join(registry, "Ana")
    ben = await join(registry, "Ben")
    await registry.set_active_interpreter("hall-1-fr", ana.participant_id, ben.participant_id, "French", "c")
    await registry.drain()

    assert [len(e.state["participants"]) for e in events] == [1, 2, 2]
    assert events[-1].state["active_interpreter_id"] == ben.participant_id


@pytest.mark.anyio
async def test_failing_subscriber_does_not_undo_the_change_or_block_others():
    registry = BoothRegistry()

    calls = []

    async def broken(event):
        calls.append(event)
        raise RuntimeError("socket gone")

    registry.subscribe(broken)
    registry.subscribe(broken)  # subscribing twice is harmless
    events = await _recorded_events(registry)  # registered after the failing subscriber
    participant = await join(registry, "Ana")
    await registry.drain()

    assert len(calls) == 1
    assert len(events) == 1
    state = await registry.get_booth("hall-1-fr")
    assert state["active_interpreter_id"] == participant.participant_id


@pytest.mark.anyio
async def test_slow_subscriber_does_not_hold_up_the_mutator():
    registry = BoothRegistry()
    release = asyncio.Event()

    async def stalled(_event):
        await release.wait()

    registry.subscribe(stalled)
    participant = await asyncio.wait_for(join(registry, "Ana"), timeout=5)

    assert (await registry.get_booth("hall-1-fr"))["active_interpreter_id"] == participant.participant_id
    release.set()
    await registry.drain()


@pytest.mark.anyio
async def test_cancelling_the_mutator_during_delivery_still_reaches_every_subscriber():
    registry = BoothRegistry()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def stalled(_event):
        entered.set()
        await release.wait()

    registry.subscribe(stalled)
    events = await _recorded_events(registry)

    async def mutate():
        await join(registry, "Ana")
        await asyncio.Event().wait()  # still running while the event is being delivered

    task = asyncio.create_task(mutate())
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await registry.drain()

    assert await registry.get_booth("hall-1-fr") is not None
    assert len(events) == 1


@pytest.mark.anyio
async def test_join_callback_runs_before_delivery_and_delivery_survives_its_failure():
    registry = BoothRegistry()
    order = []

    async def record(_event):
        order.append("delivered")

    async def announce(_participant, _state):
        order.append("announced")
        raise RuntimeError("socket closed")

    registry.subscribe(record)
    await registry.join_participant("hall-1-fr", "Ana", "interpreter", "French", "c", before_delivery=announce)
    await registry.drain()

    assert order == ["announced", "delivered"]


def test_every_booth_client_message_has_a_handler():
    assert all(inspect.iscoroutinefunction(handler) for handler in BOOTH_HANDLERS.values())
    assert set(BOOTH_HANDLERS) == {
        "booth:join",
        "booth:leave",
        "booth:chat",
        "booth:set-active",
        "booth:get-state",
        "booth:update-state",
        "booth:request-publish-ticket",
        "booth:set-broadcast-unlocked",
        "booth:initiate-handoff",
        "booth:accept-handoff",
        "booth:cancel-handoff",
    }


@pytest.mark.anyio
async def test_idle_handoff_cancel_publishes_nothing():
    registry = BoothRegistry()
    participant = await join(registry, "Ana")
    await registry.drain()
    events = await _recorded_events(registry)

    state = await registry.cancel_handoff("hall-1-fr", participant.participant_id, "French", "c")
    await registry.drain()

    assert state["handoff_state"] == "idle"
    assert events == []


@pytest.mark.anyio
async def test_creating_a_booth_publishes_only_when_the_caller_says_so():
    """Provisioning publishes a new booth after its transaction commits, not when it is created."""
    registry = BoothRegistry()
    events = await _recorded_events(registry)

    state = await registry.create_booth("pycon2026", "en", "English", 1)
    await registry.snapshot("hall-1-fr", "French", "c")
    registry.publish_state("missing-1-en")
    await registry.drain()
    assert events == []

    registry.publish_state(state["booth_id"])
    await registry.drain()
    assert [event.state for event in events] == [state]


@pytest.mark.anyio
async def test_lock_broadcast_sync_publishes_only_when_it_stops_the_broadcast():
    registry = BoothRegistry()
    await registry.set_broadcast_unlocked("hall-1-fr", True, "French", "c")
    await registry.drain()
    events = await _recorded_events(registry)

    registry.lock_broadcast_sync("hall-1-fr")
    registry.lock_broadcast_sync("hall-1-fr")  # already stopped
    registry.lock_broadcast_sync("missing-1-en")
    await registry.drain()

    assert [event.state["broadcast_unlocked"] for event in events] == [False]


# ── Choosing who is live from Mission Control (#1338) ─────────────────────────


async def _two_interpreters_a_on_air(registry):
    interpreter_a = await join(registry, "Interpreter A")
    interpreter_b = await join(registry, "Interpreter B")
    await registry.update_participant_state(
        "hall-1-fr", interpreter_a.participant_id, "French", "hall-1-fr-audio", mic_active=True, ingest_connected=True
    )
    return interpreter_a, interpreter_b


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["room_coordinator", "event_owner", "admin"])
async def test_observer_who_can_set_active_makes_an_interpreter_live(role):
    registry = BoothRegistry()
    interpreter_a, interpreter_b = await _two_interpreters_a_on_air(registry)
    await registry.initiate_handoff("hall-1-fr", interpreter_b.participant_id, "French", "hall-1-fr-audio")
    registry._dirty.clear()

    state = await registry.observer_set_active(
        "hall-1-fr", role, interpreter_b.participant_id, interpreter_a.participant_id
    )

    participants = {p["participant_id"]: p for p in state["participants"]}
    assert state["active_interpreter_id"] == interpreter_b.participant_id
    assert state["handoff_state"] == "idle"
    assert state["ingest_status"] == "disconnected"
    assert participants[interpreter_a.participant_id]["mic_active"] is False
    # The observer stays out of the booth.
    assert set(participants) == {interpreter_a.participant_id, interpreter_b.participant_id}
    # Saved for restart recovery like any other change of who is live.
    assert "hall-1-fr" in registry._dirty


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["interpreter", None, "listener"])
async def test_observer_who_cannot_set_active_is_refused(role):
    registry = BoothRegistry()
    interpreter_a, interpreter_b = await _two_interpreters_a_on_air(registry)

    with pytest.raises(PermissionError):
        await registry.observer_set_active("hall-1-fr", role, interpreter_b.participant_id)

    state = await registry.snapshot("hall-1-fr", "French", "hall-1-fr-audio")
    assert state["active_interpreter_id"] == interpreter_a.participant_id
    assert state["ingest_status"] == "connected"


@pytest.mark.anyio
async def test_observer_set_active_refuses_a_stale_view():
    """Two coordinators: the second one's click was based on who used to be live."""
    registry = BoothRegistry()
    interpreter_a, interpreter_b = await _two_interpreters_a_on_air(registry)
    interpreter_c = await join(registry, "Interpreter C")
    await registry.observer_set_active(
        "hall-1-fr", "room_coordinator", interpreter_b.participant_id, interpreter_a.participant_id
    )

    with pytest.raises(ValueError, match="just changed"):
        await registry.observer_set_active(
            "hall-1-fr", "room_coordinator", interpreter_c.participant_id, interpreter_a.participant_id
        )

    state = await registry.snapshot("hall-1-fr", "French", "hall-1-fr-audio")
    assert state["active_interpreter_id"] == interpreter_b.participant_id


@pytest.mark.anyio
async def test_observer_set_active_expects_nobody_live():
    registry = BoothRegistry()
    coordinator = await join(registry, "Coordinator", role="room_coordinator")
    interpreter = await join(registry, "Interpreter A")
    # Coordinators never take the live slot, so a lone interpreter is live already;
    # take them off to get a booth with nobody live.
    registry._booths["hall-1-fr"].active_interpreter_id = None

    state = await registry.observer_set_active("hall-1-fr", "room_coordinator", interpreter.participant_id, None)

    assert state["active_interpreter_id"] == interpreter.participant_id
    assert coordinator.participant_id in {p["participant_id"] for p in state["participants"]}


@pytest.mark.anyio
async def test_set_active_refuses_a_reconnecting_interpreter():
    registry = BoothRegistry()
    interpreter_a = await join(registry, "Interpreter A")
    interpreter_b, _ = await registry.join_participant(
        booth_id="hall-1-fr",
        display_name="Interpreter B",
        role="interpreter",
        language="French",
        channel_id="hall-1-fr-audio",
        connection_id="socket-b",
    )
    coordinator = await join(registry, "Coordinator", role="room_coordinator")
    await registry.disconnect_participant("hall-1-fr", interpreter_b.participant_id, "socket-b")

    with pytest.raises(ValueError, match="reconnecting"):
        await registry.observer_set_active("hall-1-fr", "room_coordinator", interpreter_b.participant_id)
    with pytest.raises(ValueError, match="reconnecting"):
        await registry.set_active_interpreter(
            "hall-1-fr", coordinator.participant_id, interpreter_b.participant_id, "French", "hall-1-fr-audio"
        )

    state = await registry.snapshot("hall-1-fr", "French", "hall-1-fr-audio")
    assert state["active_interpreter_id"] == interpreter_a.participant_id


@pytest.mark.anyio
async def test_observer_set_active_on_unknown_booth_creates_nothing():
    registry = BoothRegistry()

    with pytest.raises(ValueError):
        await registry.observer_set_active("hall-9-fr", "room_coordinator", "nobody")

    assert registry.get_booth_sync("hall-9-fr") is None


@pytest.mark.anyio
async def test_in_booth_set_active_also_honours_expected_active_id():
    registry = BoothRegistry()
    interpreter_a, interpreter_b = await _two_interpreters_a_on_air(registry)
    coordinator = await join(registry, "Coordinator", role="room_coordinator")

    with pytest.raises(ValueError, match="just changed"):
        await registry.set_active_interpreter(
            "hall-1-fr",
            coordinator.participant_id,
            interpreter_b.participant_id,
            "French",
            "hall-1-fr-audio",
            interpreter_b.participant_id,
        )


@pytest.mark.anyio
async def test_stuck_subscriber_is_abandoned_so_later_events_still_flow(monkeypatch):
    monkeypatch.setattr("portal.booth_state.DELIVERY_TIMEOUT_SECONDS", 0.05)
    registry = BoothRegistry()

    async def stuck(_event):
        await asyncio.Event().wait()

    registry.subscribe(stuck)
    events = await _recorded_events(registry)
    ana = await join(registry, "Ana")
    await registry.update_participant_state("hall-1-fr", ana.participant_id, "French", "c", mic_active=True)
    await asyncio.wait_for(registry.drain(), timeout=5)

    assert [e.state["participants"][0]["mic_active"] for e in events] == [False, True]


@pytest.mark.anyio
async def test_piled_up_state_events_collapse_but_chat_and_join_replies_stay_in_order(monkeypatch):
    monkeypatch.setattr("portal.booth_state.MAX_PENDING_EVENTS", 3)
    registry = BoothRegistry()
    release = asyncio.Event()
    delivered = []

    async def record(event):
        await release.wait()
        delivered.append(event)

    registry.subscribe(record)
    replies = []

    async def reply(_participant, _state):
        replies.append("joined")

    ana, _ = await registry.join_participant(
        "hall-1-fr", "Ana", "interpreter", "French", "c", before_delivery=reply
    )
    await registry.add_chat_message("hall-1-fr", ana.participant_id, "first", "French", "c")
    for on in (True, False) * 10:
        await registry.update_participant_state("hall-1-fr", ana.participant_id, "French", "c", mic_active=on)
    await registry.add_chat_message("hall-1-fr", ana.participant_id, "second", "French", "c")
    await registry.update_participant_state("hall-1-fr", ana.participant_id, "French", "c", mic_active=True)

    assert len(registry._deliveries["hall-1-fr"].queue) <= 5
    release.set()
    await registry.drain()

    assert replies == ["joined"]
    assert [e.chat_message["body"] for e in delivered if e.chat_message] == ["first", "second"]
    assert len(delivered) < 12
    assert delivered[-1].state["participants"][0]["mic_active"] is True


class _Blocked:
    """A subscriber that holds the first event it gets until released."""

    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.delivered = []

    async def __call__(self, event):
        self.entered.set()
        await self.release.wait()
        self.delivered.append(event)


@pytest.mark.anyio
async def test_sustained_chat_behind_a_blocked_subscriber_is_refused_not_queued(monkeypatch):
    monkeypatch.setattr("portal.booth_state.MAX_PENDING_EVENTS", 5)
    registry = BoothRegistry()
    sink = _Blocked()
    registry.subscribe(sink)
    ana = await join(registry, "Ana")
    await asyncio.wait_for(sink.entered.wait(), timeout=5)  # the join is now stuck in delivery

    accepted = refused = 0
    for n in range(40):
        try:
            await registry.add_chat_message("hall-1-fr", ana.participant_id, f"m{n}", "French", "c")
            accepted += 1
        except BoothBusyError:
            refused += 1
        await registry.update_participant_state("hall-1-fr", ana.participant_id, "French", "c", mic_active=bool(n % 2))
    queue = registry._deliveries["hall-1-fr"].queue

    assert (accepted, refused) == (5, 35)
    assert len(queue) <= 5 + 1
    # A refused message leaves no trace in the booth.
    assert len((await registry.get_booth("hall-1-fr"))["chat_messages"]) == 5

    sink.release.set()
    await registry.drain()
    assert [e.chat_message["body"] for e in sink.delivered if e.chat_message] == [f"m{n}" for n in range(5)]
    await registry.add_chat_message("hall-1-fr", ana.participant_id, "after", "French", "c")  # room again


@pytest.mark.anyio
async def test_refused_join_reply_is_not_queued(monkeypatch):
    monkeypatch.setattr("portal.booth_state.MAX_PENDING_EVENTS", 2)
    registry = BoothRegistry()
    sink = _Blocked()
    registry.subscribe(sink)
    await join(registry, "Ana")
    await asyncio.wait_for(sink.entered.wait(), timeout=5)

    async def reply(_participant, _state):
        return None

    for name in ("Ben", "Cleo"):
        await registry.join_participant("hall-1-fr", name, "interpreter", "French", "c", before_delivery=reply)
    with pytest.raises(BoothBusyError):
        await registry.join_participant("hall-1-fr", "Dee", "interpreter", "French", "c", before_delivery=reply)

    assert [p["display_name"] for p in (await registry.get_booth("hall-1-fr"))["participants"]] == ["Ana", "Ben", "Cleo"]
    sink.release.set()
    await registry.drain()


@pytest.mark.anyio
async def test_a_state_request_waits_behind_older_queued_states():
    """A reconnecting coordinator must not see the newest state and then an older one."""
    registry = BoothRegistry()
    sink = _Blocked()
    registry.subscribe(sink)
    await join(registry, "Ana")
    await asyncio.wait_for(sink.entered.wait(), timeout=5)
    log = []

    async def record(event):
        log.append(("event", len(event.state["participants"])))

    registry.subscribe(record)
    await join(registry, "Ben")  # state A: two participants, queued behind the stuck delivery

    async def send(state):
        log.append(("snapshot", len(state["participants"])))

    assert await registry.send_snapshot("hall-1-fr", send) is True
    assert log == []  # nothing overtakes the queue
    await join(registry, "Cleo")  # state B: three participants
    sink.release.set()
    await registry.drain()

    # The recorder joined after the first delivery began, so it sees only what follows it.
    assert log == [("event", 2), ("snapshot", 3), ("event", 3)]
    versions = [count for _kind, count in log]
    assert versions == sorted(versions)


@pytest.mark.anyio
async def test_state_request_for_an_unknown_booth_creates_nothing():
    registry = BoothRegistry()

    async def send(_state):
        raise AssertionError("nothing to send")

    assert await registry.send_snapshot("hall-9-fr", send) is False
    assert registry.get_booth_sync("hall-9-fr") is None


@pytest.mark.anyio
async def test_get_state_handler_answers_in_queue_order_and_reports_a_busy_booth(monkeypatch):
    monkeypatch.setattr("portal.booth_state.MAX_PENDING_EVENTS", 1)
    from portal.globals import booths as shared
    from portal.websockets.booth_protocol import handle_get_state
    from portal.websockets.manager import Session

    class Socket:
        def __init__(self):
            self.sent = []

        async def send_text(self, text):
            self.sent.append(json.loads(text))

    booth_id = "queue-1-en"
    sink = _Blocked()
    shared.subscribe(sink)
    try:
        await shared.join_participant(booth_id, "Ana", "interpreter", "English", "c", room_id=1)
        await asyncio.wait_for(sink.entered.wait(), timeout=5)
        session = Session(
            booth_id=booth_id, participant_id=None, language="English", channel_id="c", granted_role="room_coordinator"
        )
        ws = Socket()
        await handle_get_state(ws, session, {})
        assert ws.sent == []  # queued, not sent past the stuck delivery
        await handle_get_state(ws, session, {})  # a second one finds the queue full
        assert [m["type"] for m in ws.sent] == ["booth:error"]

        sink.release.set()
        await shared.drain()
        assert [m["type"] for m in ws.sent] == ["booth:error", "booth:state"]
    finally:
        shared._sinks.remove(sink)
        await shared.remove_booth("queue", 1, "en")
