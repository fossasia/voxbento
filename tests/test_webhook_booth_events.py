"""Booth webhooks: who is in the booth, whether it is on air, and whether captions run."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

import portal.transcription.worker as transcription
import portal.webhooks.worker as wh_worker
from portal.booth_state import BoothRegistry
from portal.roles import EVENT_OWNER, INTERPRETER
from portal.transcription.providers.base import ProviderConfig
from portal.webhooks.events import (
    BOOTH_INTERPRETER_LEFT,
    BOOTH_LIVE_STARTED,
    BOOTH_LIVE_STOPPED,
    BOOTH_TRANSCRIPTION_STARTED,
    BOOTH_TRANSCRIPTION_STOPPED,
    SESSION_STATUS_CHANGED,
)
from portal.webhooks.payloads import booth_payload

pytestmark = pytest.mark.anyio

BOOTH = "open-tech-summit-3-fr"
PLACE = {"booth_id": BOOTH, "event_slug": "open-tech-summit", "room_id": 3, "language_code": "fr"}


@pytest.fixture
def sent(monkeypatch) -> list[tuple[str, dict]]:
    """The webhooks that would be queued."""
    queued: list[tuple[str, dict]] = []

    async def enqueue(event_type: str, payload: dict) -> None:
        assert datetime.fromisoformat(payload.pop("occurred_at")).tzinfo is not None
        queued.append((event_type, payload))

    monkeypatch.setattr(wh_worker, "enqueue_webhook", enqueue)
    return queued


async def _join(registry: BoothRegistry, name: str, role: str) -> str:
    participant, _ = await registry.join_participant(
        booth_id=BOOTH, display_name=name, role=role, language="fr", channel_id="fr", connection_id=name
    )
    return participant.participant_id


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def test_leaving_the_booth_is_sent_for_interpreters_only(sent):
    registry = BoothRegistry()
    interpreter = await _join(registry, "Ines", INTERPRETER)
    owner = await _join(registry, "Olivia", EVENT_OWNER)
    for participant_id in (interpreter, owner):
        await registry.leave_participant(BOOTH, participant_id, "fr", "fr")
    # Leaving twice changes nothing.
    await registry.leave_participant(BOOTH, interpreter, "fr", "fr")
    await _settle()
    assert sent == [
        (BOOTH_INTERPRETER_LEFT, {**PLACE, "participant_id": interpreter, "display_name": "Ines"}),
    ]


async def test_a_dropped_connection_counts_as_leaving_only_after_the_grace(sent):
    registry = BoothRegistry()
    interpreter = await _join(registry, "Ines", INTERPRETER)
    await registry.disconnect_participant(BOOTH, interpreter, "Ines")
    await _settle()
    assert sent == []
    await registry.expire_participant(BOOTH, interpreter, "Ines")
    await _settle()
    assert [event_type for event_type, _ in sent] == [BOOTH_INTERPRETER_LEFT]


async def test_going_on_and_off_air_is_sent_once(sent):
    registry = BoothRegistry()
    interpreter = await _join(registry, "Ines", INTERPRETER)
    for mic, on_air in ((True, None), (None, True), (None, True), (False, None), (None, False)):
        await registry.update_participant_state(BOOTH, interpreter, "fr", "fr", mic_active=mic, ingest_connected=on_air)
    await _settle()
    assert sent == [(BOOTH_LIVE_STARTED, PLACE), (BOOTH_LIVE_STOPPED, PLACE)]


@pytest.mark.parametrize("ending", ["leaves", "stopped"])
async def test_going_off_air_with_the_interpreter_or_the_broadcast(sent, ending):
    registry = BoothRegistry()
    interpreter = await _join(registry, "Ines", INTERPRETER)
    await registry.update_participant_state(BOOTH, interpreter, "fr", "fr", ingest_connected=True)
    if ending == "leaves":
        await registry.leave_participant(BOOTH, interpreter, "fr", "fr")
    else:
        await registry.set_broadcast_unlocked(BOOTH, False, "fr", "fr")
    await _settle()
    assert [event_type for event_type, _ in sent].count(BOOTH_LIVE_STOPPED) == 1


async def test_broadcast_status_names_the_event_and_room(sent):
    await BoothRegistry().set_broadcast_unlocked(BOOTH, True, "fr", "fr")
    await _settle()
    assert sent == [(SESSION_STATUS_CHANGED, {**PLACE, "is_active": True})]


async def test_captions_start_once_while_ffmpeg_is_retried(sent, monkeypatch):
    attempts = 0

    class Process:
        async def __aenter__(self):
            nonlocal attempts
            attempts += 1
            return self

        async def __aexit__(self, *_exc):
            return False

    class Provider:
        sample_rate = 16000

        async def run_stream(self, *_args):
            if attempts == 3:
                session.stop_event.set()
                session.state = transcription.State.STOPPING

    monkeypatch.setattr(transcription, "FfmpegProcess", lambda *_args: Process())
    session = transcription.TranscriptionWorkerSession(
        "open-tech-summit", "fr", BOOTH, None, "deepgram", "nova-3", ProviderConfig(api_key=None), room_id=None
    )
    session.provider = Provider()
    monkeypatch.setattr(session.stop_event, "wait", lambda: asyncio.sleep(0))
    await session._run_loop()

    assert attempts == 3
    data = {**PLACE, "session_id": session.session_id}
    assert sent == [(BOOTH_TRANSCRIPTION_STARTED, data), (BOOTH_TRANSCRIPTION_STOPPED, data)]


def test_payload_of_a_booth_without_a_room_has_just_its_id():
    payload = booth_payload("legacy", session_id="s")
    assert (payload["booth_id"], payload["session_id"]) == ("legacy", "s")
    assert "event_slug" not in payload
