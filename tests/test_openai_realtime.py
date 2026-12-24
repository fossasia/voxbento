"""OpenAI realtime captions use the GA transcription handshake (#1416), checked without a key."""

from __future__ import annotations

import asyncio
import json

import pytest
import websockets

from portal import live_demo_ai
from portal.live_demo import AudioPipe
from portal.models import LiveDemoSettings
from portal.room_setup import SPEECH_MODELS, booth_speech_models
from portal.transcription.constants import ALLOWED_MODELS, RETIRED_OPENAI_REALTIME_MODELS, ProviderEnum
from portal.transcription.providers import openai
from portal.transcription.providers.base import ProviderConfig


class Socket:
    """Records the handshake and answers the EOF commit with the given server events."""

    def __init__(self, events: list[dict]):
        self.events = list(events)
        self.sent: list[dict] = []
        self.committed = asyncio.Event()
        self.url = None
        self.headers = None

    def connect(self, url, **kwargs):
        self.url = url
        self.headers = kwargs.get("additional_headers")
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def send(self, raw):
        data = json.loads(raw)
        self.sent.append(data)
        if data.get("type") == "input_audio_buffer.commit":
            self.committed.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.committed.wait()
        if self.events:
            return json.dumps(self.events.pop(0))
        await asyncio.Future()


async def _run(monkeypatch, model: str, events: list[dict] | None = None, language: str = "en"):
    socket = Socket(events or [])
    monkeypatch.setattr(websockets, "connect", socket.connect)
    monkeypatch.setattr(openai, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.05)
    pipe = AudioPipe()
    pipe.write(b"\x01\x01" * 3000)
    pipe.close()
    messages: list[dict] = []

    async def broadcast(_, message):
        messages.append(message)

    await asyncio.wait_for(
        openai.OpenAIProvider().run_stream(pipe, language, model, ProviderConfig("sk-test"), broadcast, "demo"), 1
    )
    return socket, messages


def _session_update(transcription: dict) -> dict:
    return {
        "type": "session.update",
        "session": {
            "type": "transcription",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "transcription": transcription,
                    "turn_detection": None,
                }
            },
        },
    }


@pytest.mark.anyio
async def test_connects_with_transcription_intent_and_no_beta_header(monkeypatch):
    socket, _ = await _run(monkeypatch, "gpt-realtime-whisper")
    assert socket.url == "wss://api.openai.com/v1/realtime?intent=transcription"
    assert socket.headers == {"Authorization": "Bearer sk-test"}


@pytest.mark.anyio
async def test_session_update_puts_the_model_in_the_transcription_config(monkeypatch):
    socket, _ = await _run(monkeypatch, "gpt-realtime-whisper", language="de")
    assert socket.sent[0] == _session_update({"model": "gpt-realtime-whisper", "language": "de"})
    assert socket.sent[-1] == {"type": "input_audio_buffer.commit"}


@pytest.mark.anyio
async def test_live_transcribe_sends_languages_not_language(monkeypatch):
    socket, _ = await _run(monkeypatch, "gpt-live-transcribe", language="fr")
    assert socket.sent[0] == _session_update({"model": "gpt-live-transcribe", "languages": ["fr"]})


@pytest.mark.anyio
@pytest.mark.parametrize("retired", ["gpt-4o-realtime-preview", "gpt-4o-mini-realtime-preview"])
async def test_a_saved_retired_model_streams_with_its_replacement(monkeypatch, retired):
    socket, _ = await _run(monkeypatch, retired)
    assert socket.sent[0] == _session_update({"model": "gpt-live-transcribe", "languages": ["en"]})


@pytest.mark.anyio
async def test_ga_transcription_events_become_captions(monkeypatch):
    item = {"item_id": "item_003", "content_index": 0}
    events = [
        {"type": "session.updated", "session": {"type": "transcription"}},
        {"type": "input_audio_buffer.committed", "item_id": "item_003"},
        {"type": "conversation.item.input_audio_transcription.delta", **item, "delta": "Hello,"},
        {"type": "conversation.item.input_audio_transcription.delta", **item, "delta": " how are"},
        {"type": "conversation.item.input_audio_transcription.completed", **item, "transcript": "Hello, how are you?"},
    ]
    _, messages = await _run(monkeypatch, "gpt-live-transcribe", events)
    captions = [(m["status"], m["text"]) for m in messages if m.get("type") == "caption"]
    assert captions == [("partial", "Hello,"), ("partial", "Hello, how are"), ("final", "Hello, how are you?")]


@pytest.mark.anyio
async def test_long_turn_is_finalized_once_after_cumulative_deltas(monkeypatch):
    words = [f"word{index}" for index in range(60)]
    transcript = " ".join(words)
    events = [
        {"type": "conversation.item.input_audio_transcription.delta", "delta": " ".join(words[:49])},
        {"type": "conversation.item.input_audio_transcription.delta", "delta": f" {words[49]}"},
        {"type": "conversation.item.input_audio_transcription.delta", "delta": f" {words[50]}"},
        {"type": "conversation.item.input_audio_transcription.delta", "delta": f" {' '.join(words[51:])}"},
        {"type": "conversation.item.input_audio_transcription.completed", "transcript": transcript},
    ]

    _, messages = await _run(monkeypatch, "gpt-live-transcribe", events)

    finalized = [
        message["text"] for message in messages if message.get("type") == "caption" and message.get("status") == "final"
    ]
    assert finalized == [transcript]
    assert finalized[0].split() == words


@pytest.mark.anyio
async def test_pending_long_turn_is_finalized_when_eof_drain_times_out(monkeypatch):
    words = [f"word{index}" for index in range(60)]
    transcript = " ".join(words)
    events = [
        {"type": "conversation.item.input_audio_transcription.delta", "delta": " ".join(words[:49])},
        {"type": "conversation.item.input_audio_transcription.delta", "delta": f" {words[49]}"},
        {"type": "conversation.item.input_audio_transcription.delta", "delta": f" {words[50]}"},
        {"type": "conversation.item.input_audio_transcription.delta", "delta": f" {' '.join(words[51:])}"},
    ]

    _, messages = await _run(monkeypatch, "gpt-live-transcribe", events)

    finalized = [
        message["text"] for message in messages if message.get("type") == "caption" and message.get("status") == "final"
    ]
    assert finalized == [transcript]
    assert finalized[0].split() == words


@pytest.mark.anyio
async def test_a_rejected_session_is_logged(monkeypatch, caplog):
    error = {"type": "error", "error": {"type": "invalid_request_error", "message": "Unknown model."}}
    with caplog.at_level("WARNING", logger=openai.__name__):
        _, messages = await _run(monkeypatch, "gpt-live-transcribe", [error])
    assert not [m for m in messages if m.get("type") == "caption"]
    assert "Unknown model." in caplog.text


def test_shut_down_preview_models_are_no_longer_offered():
    openai_models = ALLOWED_MODELS[ProviderEnum.OPENAI]
    assert not openai_models & set(RETIRED_OPENAI_REALTIME_MODELS)
    assert set(RETIRED_OPENAI_REALTIME_MODELS.values()) <= openai_models
    assert not {key for key in live_demo_ai.SPEECH_CHOICES if key.split("|", 1)[1] in RETIRED_OPENAI_REALTIME_MODELS}
    offered = {value for value, _ in SPEECH_MODELS["openai"]}
    assert not offered & set(RETIRED_OPENAI_REALTIME_MODELS)
    assert "gpt-live-transcribe" in {value for value, _ in booth_speech_models()["openai"]}


def test_a_live_demo_saved_with_a_retired_model_falls_back():
    row = LiveDemoSettings(
        speech_choice="openai|gpt-4o-realtime-preview",
        translation_choice=live_demo_ai.DEFAULTS["translation_choice"],
        voice_provider="none",
        voice="",
        voice_enabled=False,
    )
    ai = live_demo_ai.load_demo_ai(row)
    assert (ai.speech_provider, ai.speech_model) == ("local", "base")
    assert any("speech choice" in problem for problem in ai.problems)


@pytest.mark.anyio
async def test_a_stalled_final_cannot_hold_up_shutdown_after_eof(monkeypatch):
    """The end-of-stream flush shares the drain deadline, so a send that never returns cannot hang it."""
    socket = Socket([{"type": "conversation.item.input_audio_transcription.completed", "transcript": "Last words."}])
    monkeypatch.setattr(websockets, "connect", socket.connect)
    monkeypatch.setattr(openai, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(openai, "EOF_FLUSH_MIN_SECONDS", 0.05)
    pipe = AudioPipe()
    pipe.write(b"\x01\x01" * 3000)
    pipe.close()
    attempts: list[str] = []

    async def broadcast(_, message):
        if message.get("status") == "final":
            attempts.append(message["text"])
            await asyncio.Future()  # a send that never completes

    await asyncio.wait_for(
        openai.OpenAIProvider().run_stream(
            pipe, "en", "gpt-live-transcribe", ProviderConfig("sk-test"), broadcast, "demo"
        ),
        1,
    )
    assert attempts and set(attempts) == {"Last words."}
