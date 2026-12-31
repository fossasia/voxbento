"""Home-page live demo: request validation, glossary, settings, utterance segmentation, the
session pipeline, the public /ws/demo/live endpoint (with fake engines, so no models are
loaded) and the admin settings page."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect

import portal.globals as pg
from portal import live_demo, live_demo_ai, rate_limit
from portal.auth import create_user_token, hash_password
from portal.config import settings
from portal.crypto import decrypt_val, encrypt_val
from portal.database import configure, create_event, create_room, create_user, dispose, get_session, init_db
from portal.models import AIVocabularyEntry, LiveDemoSettings
from portal.routers.demo import router as demo_router
from portal.transcription.providers import local
from portal.translations.providers.remote import RemoteTranslationEngine
from portal.translations.vocabulary import VocabularyEntryInput
from portal.tts.constants import SUPERTONIC_SUPPORTED_LANGS

FRAME_SECONDS = 0.1
FRAME_SAMPLES = int(live_demo.SAMPLE_RATE * FRAME_SECONDS)
ORIGIN = {"origin": "http://testserver"}
#: Lets a test push audio faster than real time.
FAST = float("inf")

DEMO = live_demo.DemoSettings(
    enabled=True,
    voice_enabled=True,
    whisper_model="base",
    max_sessions=2,
    max_session_seconds=120,
    sessions_per_ip_per_hour=12,
    max_targets=3,
)


def speech_frame(amplitude: int = 4000) -> bytes:
    t = np.arange(FRAME_SAMPLES) / live_demo.SAMPLE_RATE
    return (np.sin(2 * np.pi * 220 * t) * amplitude).astype(np.int16).tobytes()


def silence_frame() -> bytes:
    return np.zeros(FRAME_SAMPLES, dtype=np.int16).tobytes()


def lang(code: str) -> live_demo.DemoLanguage:
    return next(item for item in live_demo.demo_languages(SUPERTONIC_SUPPORTED_LANGS) if item.code == code)


def keep(term: str, language: str = "all") -> VocabularyEntryInput:
    return VocabularyEntryInput(source_term=term, target_language=language, target_term=term)


@pytest.fixture(autouse=True)
def demo_state(monkeypatch):
    monkeypatch.setattr(settings, "live_demo_enabled", True)
    # Voice is decided by the installed package; pin it so tests behave the same everywhere.
    monkeypatch.setattr(live_demo, "voice_installed", lambda: True)
    monkeypatch.setattr(live_demo, "_active_sessions", 0)
    monkeypatch.setattr(live_demo, "_cached_settings", None)
    monkeypatch.setattr(rate_limit, "_rates", {})
    monkeypatch.setattr(live_demo, "_usage_day", None)
    monkeypatch.setattr(live_demo, "_usage_seconds", 0.0)


# ── Request validation ────────────────────────────────────────────────────────


def test_languages_are_limited_to_the_local_translator_and_voice_follows_supertonic():
    languages = {item.code: item for item in live_demo.demo_languages(SUPERTONIC_SUPPORTED_LANGS)}
    assert {"en", "es", "ja", "ko", "th"} <= set(languages)
    assert languages["es"].voice is True
    # Thai is translated by NLLB but Supertonic has no Thai voice.
    assert languages["th"].voice is False
    assert not any(item.voice for item in live_demo.demo_languages())


def test_public_config_exposes_languages_limits_and_site_glossary_only():
    demo = dataclasses.replace(DEMO, glossary=(keep("VoxBento"),))
    config = live_demo.public_config(demo)
    assert config["enabled"] is True
    assert config["max_targets"] == 3
    assert config["max_seconds"] == 120
    assert {"code": "es", "name": "Spanish", "voice": True} in config["languages"]
    assert config["glossary"] == [{"term": "VoxBento", "lang": "all", "translation": "VoxBento"}]
    assert set(config) == {
        "enabled",
        "languages",
        "max_targets",
        "max_seconds",
        "sample_rate",
        "max_glossary",
        "glossary",
    }


def test_public_config_says_only_disabled_when_off():
    assert live_demo.public_config(dataclasses.replace(DEMO, enabled=False)) == {"enabled": False}
    assert live_demo.public_config(dataclasses.replace(DEMO, server_allowed=False)) == {"enabled": False}


def test_parse_start_accepts_a_valid_request_and_drops_the_spoken_language_from_targets():
    request = live_demo.parse_start(
        {"source": "en", "targets": ["es", "en", "ja", "es"], "listen": "ja", "names": "VoxBento, Eventyay"},
        DEMO,
    )
    assert request.source.code == "en"
    assert [t.code for t in request.targets] == ["es", "ja"]
    assert request.listen == "ja"
    assert request.hints == ("VoxBento", "Eventyay")
    assert request.whisper_model == "base"


@pytest.mark.parametrize(
    "message",
    [
        {"source": "xx", "targets": ["es"]},
        {"source": "en", "targets": "es"},
        {"source": "en", "targets": ["en"]},
        {"source": "en", "targets": ["zz"]},
        {"source": "en", "targets": ["es", "fr", "de", "it"]},
        {"source": "en", "targets": ["es"], "names": ["not", "text"]},
        {"source": "en", "targets": ["es"], "names": "x" * (live_demo.MAX_NAMES_CHARS + 1)},
        {"source": "en", "targets": ["es"], "glossary": "keynote"},
        {"source": "en", "targets": ["es"], "glossary": [{"term": ""}]},
        {"source": "en", "targets": ["es"], "glossary": [{"term": "keynote", "lang": "fr", "translation": "x"}]},
        {"source": "en", "targets": ["es"], "glossary": [{"term": "x" * 81}]},
        {"source": "en", "targets": ["es"], "glossary": [{"term": f"t{i}"} for i in range(11)]},
        {"source": "en", "targets": ["es"], "glossary": [{"term": "@SUM(A1)"}]},
    ],
)
def test_parse_start_rejects_requests_the_demo_does_not_offer(message):
    with pytest.raises(live_demo.DemoRequestError):
        live_demo.parse_start(message, DEMO)


def test_parse_start_uses_the_admins_language_limit():
    with pytest.raises(live_demo.DemoRequestError, match="up to 1"):
        live_demo.parse_start({"source": "en", "targets": ["es", "fr"]}, dataclasses.replace(DEMO, max_targets=1))


def test_listen_falls_back_to_none_for_a_captions_only_or_unchosen_language():
    assert live_demo.parse_start({"source": "en", "targets": ["th"], "listen": "th"}, DEMO).listen is None
    assert live_demo.parse_start({"source": "en", "targets": ["es"], "listen": "fr"}, DEMO).listen is None
    no_voice = dataclasses.replace(DEMO, voice_enabled=False)
    assert live_demo.parse_start({"source": "en", "targets": ["es"], "listen": "es"}, no_voice).listen is None


def test_parse_names_dedupes_and_caps_the_count():
    raw = "Ada, ada,  Grace   Hopper\nLinus," + ",".join(f"n{i}" for i in range(20))
    names = live_demo.parse_names(raw)
    assert names[:3] == ("Ada", "Grace Hopper", "Linus")
    assert len(names) == live_demo.MAX_NAMES


def test_clean_transcript_drops_noise_hallucinations():
    assert live_demo.clean_transcript("  Thank you. ") == ""
    assert live_demo.clean_transcript(" Hello   there ") == "Hello there"


# ── Glossary ──────────────────────────────────────────────────────────────────


def test_parse_glossary_reads_keep_all_and_per_language_lines():
    entries, errors = live_demo.parse_glossary(
        "# site terms\nVoxBento\n\nkeynote = plenary session\nkeynote = fr: séance plénière\nhttps = ok: no\n"
    )
    assert errors == []
    assert [(e.source_term, e.target_language, e.target_term) for e in entries] == [
        ("VoxBento", "all", "VoxBento"),
        ("keynote", "all", "plenary session"),
        ("keynote", "fr", "séance plénière"),
        # "ok" is not a language code, so the whole right-hand side is the translation.
        ("https", "all", "ok: no"),
    ]


def test_parse_glossary_reports_each_bad_line():
    _, errors = live_demo.parse_glossary("keynote =\nVoxBento\nvoxbento\n@SUM(A1)\nterm = fr: =cmd")
    assert errors[0].startswith("Line 1:")
    assert "already in the glossary" in errors[1]
    assert errors[2].startswith("Line 4:") and "formula" in errors[2]
    assert errors[3].startswith("Line 5:") and "formula" in errors[3]


def test_parse_glossary_stays_fast_on_long_runs_of_spaces():
    import time

    started = time.perf_counter()
    entries, errors = live_demo.parse_glossary("keynote = fr :" + " " * 200_000 + "plénière")
    assert time.perf_counter() - started < 0.5
    assert errors == []
    assert (entries[0].target_language, entries[0].target_term) == ("fr", "plénière")


def test_parse_glossary_caps_entries():
    entries, errors = live_demo.parse_glossary("\n".join(f"term{i}" for i in range(105)), limit=100)
    assert len(entries) == 100
    assert errors == ["The glossary can hold 100 entries."]


def test_visitor_entries_win_over_names_and_the_site_glossary():
    demo = dataclasses.replace(
        DEMO,
        glossary=(
            VocabularyEntryInput("keynote", "all", "plenary"),
            keep("VoxBento"),
        ),
    )
    request = live_demo.parse_start(
        {
            "source": "en",
            "targets": ["fr", "es"],
            "names": "Siobhan Nguyen",
            "glossary": [{"term": "Keynote", "lang": "all", "translation": "conférence"}],
        },
        demo,
    )
    terms = [(e.source_term, e.target_language, e.target_term) for e in request.glossary]
    assert terms == [
        ("Keynote", "all", "conférence"),
        ("Siobhan Nguyen", "all", "Siobhan Nguyen"),
        ("VoxBento", "all", "VoxBento"),
    ]
    assert request.hints == ("Keynote", "Siobhan Nguyen", "VoxBento")


def test_a_language_specific_entry_beats_an_all_languages_one():
    glossary = (VocabularyEntryInput("keynote", "all", "plenary"), VocabularyEntryInput("keynote", "fr", "plénière"))
    assert [e.target_term for e in live_demo.entries_for(glossary, "fr")] == ["plénière"]
    assert [e.target_term for e in live_demo.entries_for(glossary, "es")] == ["plenary"]


def test_speech_hints_fit_whispers_prompt():
    glossary = tuple(keep(f"term number {i}") for i in range(100))
    hints = live_demo.speech_hints(glossary)
    assert sum(len(h) + 2 for h in hints) <= live_demo.MAX_HINT_CHARS
    assert hints[0] == "term number 0"


@pytest.mark.anyio
async def test_local_translate_uses_the_engine_with_each_languages_glossary(monkeypatch):
    calls = []

    class FakeTranslator:
        async def translate_batch(self, source, targets, texts, context, *, model, api_key=None):
            calls.append((source, targets, texts, context, model))
            return [[f"{texts[0]} ({target.code})" if target.code != "ja" else None for target in targets]]

    monkeypatch.setattr(live_demo, "_translator", lambda: FakeTranslator())
    glossary = (VocabularyEntryInput("keynote", "fr", "plénière"), keep("VoxBento"))
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("fr"), lang("ja")), listen=None, glossary=glossary)
    result = await live_demo._local_translate("The keynote.", request, request.targets)
    assert result == {"fr": "The keynote. (fr)", "ja": ""}
    source, targets, texts, context, model = calls[0]
    assert (source.code, [t.code for t in targets], texts) == ("en", ["fr", "ja"], ["The keynote."])
    assert [e.target_term for e in context.vocabulary["fr"]] == ["plénière", "VoxBento"]
    assert [e.target_term for e in context.vocabulary["ja"]] == ["VoxBento"]
    assert model == settings.live_demo_translation_model


# ── Settings ──────────────────────────────────────────────────────────────────


def test_env_defaults_apply_before_anything_is_saved_and_the_demo_starts_off(monkeypatch):
    monkeypatch.setattr(settings, "live_demo_max_sessions", 4)
    demo = live_demo.settings_from_row(None)
    assert demo.max_sessions == 4
    # An upgrade never exposes the demo: an Admin switches it on.
    assert demo.server_allowed and not demo.live


def test_server_switch_overrides_saved_settings(monkeypatch):
    monkeypatch.setattr(settings, "live_demo_enabled", False)
    row = LiveDemoSettings(
        id=1,
        enabled=True,
        voice_enabled=True,
        whisper_model="small",
        max_sessions=3,
        max_session_seconds=60,
        sessions_per_ip_per_hour=5,
        max_targets=2,
        glossary="VoxBento",
    )
    demo = live_demo.settings_from_row(row)
    assert demo.enabled and not demo.live
    assert demo.whisper_model == "small"
    assert [e.source_term for e in demo.glossary] == ["VoxBento"]


# ── Chunking ──────────────────────────────────────────────────────────────────


def frames(count: int, make=speech_frame) -> list[bytes]:
    return [make() for _ in range(count)]


def test_chunker_cuts_three_second_chunks_while_someone_talks():
    chunker = live_demo.Chunker()
    chunks = [c for f in frames(90) if (c := chunker.push(f))]
    assert len(chunks) == 3
    assert all(len(c.audio) == live_demo.Chunker.CHUNK_BYTES and c.has_speech for c in chunks)
    assert not any(c.ends_utterance for c in chunks)


def test_chunker_marks_silent_chunks_and_needs_no_flush_for_them():
    chunker = live_demo.Chunker()
    chunks = [c for f in frames(30, silence_frame) if (c := chunker.push(f))]
    assert chunks == [live_demo.Chunk(silence_frame() * 30, has_speech=False)]
    assert chunker.flush() is None


def test_chunker_finishes_the_caption_at_a_pause():
    chunker = live_demo.Chunker()
    for f in frames(8):
        assert chunker.push(f) is None
    ended = [c for f in frames(10, silence_frame) if (c := chunker.push(f))]
    assert len(ended) == 1
    assert ended[0].ends_utterance and ended[0].has_speech
    assert len(ended[0].audio) == 15 * len(speech_frame())


def test_chunker_ignores_steady_background_noise():
    chunker = live_demo.Chunker()
    for _ in range(50):
        chunker.push(speech_frame(amplitude=200))
    assert not chunker.speaking


def test_merged_chunks_keep_all_audio_in_order():
    first = live_demo.Chunk(b"aaaa", has_speech=False)
    second = live_demo.Chunk(b"bbbb", has_speech=True, ends_utterance=True)
    assert first.merged_with(second) == live_demo.Chunk(b"aaaabbbb", True, True)


def test_prompt_echo_is_recognised():
    hints = ("Eventyay", "VoxBento", "Arnav", "Fossasia")
    assert live_demo.is_prompt_echo("Arnav, Eventyay, Voxbento, Fossasia.", hints)
    assert live_demo.is_prompt_echo("Glossary: Eventyay.", hints)
    assert not live_demo.is_prompt_echo("Welcome to Eventyay.", hints)
    # Real speech that only starts with the word is kept, with or without a glossary.
    assert not live_demo.is_prompt_echo("Glossary entries help translators.", hints)
    assert not live_demo.is_prompt_echo("Glossary entries help translators.", ())
    # A glossary term said on its own is speech, not an echo, single- or multi-word.
    assert not live_demo.is_prompt_echo("Arnav.", hints)
    assert not live_demo.is_prompt_echo("Good morning!", (*hints, "Good morning"))
    assert live_demo.is_prompt_echo("Good morning, Arnav.", (*hints, "Good morning"))
    assert not live_demo.is_prompt_echo("Welcome.", ())


@pytest.mark.anyio
async def test_local_transcribe_uses_the_booth_whisper_with_a_glossary_prompt(monkeypatch):
    outputs = ["Welcome to Eventyay.", "Eventyay, VoxBento."]
    calls = []

    class FakeWhisper:
        async def process_chunk(self, chunk, language, model, config, booth_state=None, *, prompt=None):
            calls.append((language, model, booth_state, prompt))
            return outputs.pop(0)

    monkeypatch.setattr(live_demo, "_whisper", FakeWhisper())
    request = live_demo.DemoRequest(
        source=lang("en"), targets=(lang("fr"),), listen=None, glossary=(keep("Eventyay"), keep("VoxBento"))
    )
    state = live_demo.BoothTranscriptionState(booth_id="x")
    assert await live_demo._local_transcribe(b"\0\0", request, state) == "Welcome to Eventyay."
    no_glossary = live_demo.DemoRequest(source=lang("en"), targets=(lang("fr"),), listen=None)
    outputs.insert(0, "Glossary entries help translators.")
    assert await live_demo._local_transcribe(b"\0\0", no_glossary, state) == "Glossary entries help translators."
    # Whisper only repeated its prompt: nothing was said.
    assert await live_demo._local_transcribe(b"\0\0", request, state) == ""
    assert calls[0] == ("en", "base", state, "Glossary: Eventyay, VoxBento.")


# ── Session pipeline ──────────────────────────────────────────────────────────


class FakeEngines:
    def __init__(self, texts: list[str] | None = None) -> None:
        self.calls: list[tuple[str, object]] = []
        self.texts = texts

    async def transcribe(self, audio: bytes, request: live_demo.DemoRequest, state) -> str:
        self.calls.append(("transcribe", len(audio)))
        return self.texts.pop(0) if self.texts else "hello world"

    async def translate(self, text: str, request: live_demo.DemoRequest, targets) -> dict[str, str]:
        self.calls.append(("translate", tuple(t.code for t in targets)))
        return {target.code: f"{text} [{target.code}]" for target in targets}

    async def synthesize(self, text: str, language: str) -> bytes:
        self.calls.append(("synthesize", language))
        return b"\x01\x00" * 10

    def engines(self) -> live_demo.Engines:
        return live_demo.Engines(self.transcribe, self.translate, self.synthesize)


def collector():
    sent: list[object] = []

    async def send_json(message):
        sent.append(message)

    async def send_bytes(data):
        sent.append(data)

    return sent, send_json, send_bytes


@pytest.mark.anyio
async def test_session_sends_caption_translations_and_voice_for_the_listened_language():
    fake = FakeEngines()
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"), lang("ja")), listen="ja")
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=fake.engines(), audio_lead_seconds=FAST)
    session.start()
    for _ in range(8):
        session.push_audio(speech_frame())
    await session.finish()

    finals = [m for m in sent if isinstance(m, dict) and m["type"] == "final"]
    assert finals == [{"type": "final", "id": 1, "text": "hello world"}]
    translations = [(m["lang"], m["text"]) for m in sent if isinstance(m, dict) and m["type"] == "translation"]
    # The language being heard is translated first, on its own, so its voice can start.
    assert translations == [("ja", "hello world [ja]"), ("es", "hello world [es]")]
    assert [c[0] for c in fake.calls if c[0] != "transcribe"] == ["translate", "synthesize", "translate"]
    # Only the language being listened to is spoken; its header comes right before its audio.
    audio_index = next(i for i, m in enumerate(sent) if isinstance(m, dict) and m["type"] == "audio")
    assert sent[audio_index]["lang"] == "ja"
    assert sent[audio_index + 1] == b"\x01\x00" * 10
    assert ("synthesize", "es") not in fake.calls


@pytest.mark.anyio
async def test_session_skips_voice_after_switching_to_a_captions_only_language():
    fake = FakeEngines()
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"), lang("th")), listen="es")
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=fake.engines(), audio_lead_seconds=FAST)
    session.set_listen("th")
    assert session.listen is None
    session.start()
    for _ in range(8):
        session.push_audio(speech_frame())
    await session.finish()
    assert not any(isinstance(m, bytes) for m in sent)


@pytest.mark.anyio
async def test_a_failing_translation_leaves_the_rows_blank_and_captions_continue():
    fake = FakeEngines(["One sentence here.", "Another one."])

    async def broken_translate(text, request, targets):
        raise RuntimeError("model crashed")

    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"), lang("fr")), listen=None)
    engines = live_demo.Engines(fake.transcribe, broken_translate, fake.synthesize)
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=engines, audio_lead_seconds=FAST)
    session.start()
    for f in frames(5):
        session.push_audio(f)
    await session.finish()
    rows = [(m["lang"], m["text"]) for m in sent if isinstance(m, dict) and m["type"] == "translation"]
    assert rows == [("es", ""), ("fr", "")]
    # The page tells the visitor, whose rows would otherwise just keep their last translation.
    assert all(m["failed"] is True for m in sent if isinstance(m, dict) and m["type"] == "translation")
    assert [m["text"] for m in sent if isinstance(m, dict) and m["type"] == "final"] == ["One sentence here."]


@pytest.mark.anyio
@pytest.mark.parametrize("skipped", ["queue full", "stale"])
async def test_a_skipped_segment_is_not_reported_as_a_failure(monkeypatch, skipped):
    class StaleJob:
        async def __aenter__(self):
            raise live_demo.StaleTranslationJob(5.0)

        async def __aexit__(self, *exc):
            return False

        def close(self):
            pass

    job = None if skipped == "queue full" else StaleJob()
    monkeypatch.setattr(live_demo, "scheduler_for", lambda *args: SimpleNamespace(admit=lambda *args: job))
    fake = FakeEngines(["One sentence here."])
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen=None)
    engines = live_demo.Engines(fake.transcribe, live_demo._local_translate, fake.synthesize)
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=engines, audio_lead_seconds=FAST)
    session.start()
    for f in frames(5):
        session.push_audio(f)
    await session.finish()
    translations = [m for m in sent if isinstance(m, dict) and m["type"] == "translation"]
    assert translations == [{"type": "translation", "id": 1, "lang": "es", "text": ""}]


@pytest.mark.anyio
async def test_captions_finish_at_each_sentence_while_someone_keeps_talking():
    fake = FakeEngines(["Welcome to the summit, everyone.", "Our first speaker", "joins us on stage now."])
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen=None)
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=fake.engines(), audio_lead_seconds=FAST)
    session.start()

    def finals():
        return [m["text"] for m in sent if isinstance(m, dict) and m["type"] == "final"]

    for _ in range(2):
        for f in frames(30):
            session.push_audio(f)
        await asyncio.sleep(0.05)
    # The first sentence is finished while the visitor is still talking; the rest shows as words so far.
    assert finals() == ["Welcome to the summit, everyone."]
    assert {"type": "partial", "id": 2, "text": "Our first speaker"} in sent

    for f in frames(30):
        session.push_audio(f)
    await asyncio.sleep(0.05)
    assert finals() == ["Welcome to the summit, everyone.", "Our first speaker joins us on stage now."]
    await session.finish()


@pytest.mark.anyio
async def test_waiting_chunks_are_transcribed_in_one_call():
    fake = FakeEngines()
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen=None)
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=fake.engines(), audio_lead_seconds=FAST)
    session.start()
    for f in frames(60):
        session.push_audio(f)
    await session.finish()
    # Two waiting chunks (and the pause that ends them): six seconds of audio, transcribed once.
    assert [c for c in fake.calls if c[0] == "transcribe"] == [("transcribe", 6 * live_demo.BYTES_PER_SECOND)]


@pytest.mark.anyio
async def test_older_captions_are_skipped_when_they_pile_up():
    fake = FakeEngines()
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen="es")
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=fake.engines(), audio_lead_seconds=FAST)
    session.start()
    for text in ("One.", "Two.", "Three."):
        await session._on_caption("stream", {"status": "final", "text": text})
    await session.finish()
    spoken = [m["id"] for m in sent if isinstance(m, dict) and m["type"] == "audio"]
    translated = [m["id"] for m in sent if isinstance(m, dict) and m["type"] == "translation"]
    # Rows show only the latest caption: the backlog is skipped, not translated late.
    assert translated == [3]
    assert spoken == [3]


@pytest.mark.anyio
async def test_audio_faster_than_real_time_is_dropped():
    fake = FakeEngines()
    sent, send_json, send_bytes = collector()
    now = [100.0]
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen=None)
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=fake.engines(), clock=lambda: now[0])
    # Ten seconds of audio sent in an instant: only the allowed lead (3 s) is taken.
    for f in frames(100):
        session.push_audio(f)
    assert session._received == 3 * live_demo.BYTES_PER_SECOND
    # As real time passes, audio is accepted again.
    now[0] += 2.0
    for f in frames(20):
        session.push_audio(f)
    assert session._received == 5 * live_demo.BYTES_PER_SECOND


def test_chunks_beyond_the_queue_limit_are_dropped():
    fake = FakeEngines()
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen=None)
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=fake.engines(), audio_lead_seconds=FAST)
    # Not started, so nothing takes chunks off the queue.
    for f in frames(30 * (live_demo.MAX_QUEUED_CHUNKS + 3)):
        session.push_audio(f)
    assert session._chunks.qsize() == live_demo.MAX_QUEUED_CHUNKS


@pytest.mark.anyio
async def test_a_try_that_ends_in_silence_finishes_at_once():
    fake = FakeEngines()
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen=None)
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=fake.engines(), audio_lead_seconds=FAST)
    session.start()
    # Three seconds of silence queue a silent chunk; stopping then queues the end right behind it.
    for f in frames(30, silence_frame):
        session.push_audio(f)
    await asyncio.wait_for(session.finish(), 1)
    assert [c for c in fake.calls if c[0] == "transcribe"] == []


def test_admission_is_capped():
    assert live_demo.try_admit(2)
    assert live_demo.try_admit(2)
    assert not live_demo.try_admit(2)
    live_demo.release()
    assert live_demo.try_admit(2)


# ── WebSocket endpoint ────────────────────────────────────────────────────────


@pytest.fixture
def demo_config(monkeypatch):
    """The settings the endpoint sees; tests change fields on it."""
    holder = {"demo": DEMO}

    async def current() -> live_demo.DemoSettings:
        return holder["demo"]

    monkeypatch.setattr(live_demo, "current_settings", current)
    return holder


@pytest.fixture
def client(monkeypatch, demo_config):
    fake = FakeEngines()

    async def no_warm_up(demo) -> None:
        return None

    monkeypatch.setattr(live_demo, "LOCAL_ENGINES", fake.engines())
    monkeypatch.setattr(live_demo, "warm_up", no_warm_up)
    app = FastAPI()
    app.include_router(demo_router)
    return TestClient(app)


START = {"type": "start", "source": "en", "targets": ["es"], "listen": "es", "names": ""}


def test_config_endpoint_follows_the_admin_switch(client, demo_config):
    response = client.get("/api/demo/live/config")
    assert response.status_code == 200
    assert response.json()["enabled"] is True
    assert response.headers["cache-control"] == "no-store"
    demo_config["demo"] = dataclasses.replace(DEMO, enabled=False)
    assert client.get("/api/demo/live/config").json() == {"enabled": False}


def test_socket_runs_a_whole_demo(client):
    with client.websocket_connect("/ws/demo/live", headers=ORIGIN) as ws:
        ws.send_json({**START, "glossary": [{"term": "keynote", "lang": "es", "translation": "plenaria"}]})
        assert ws.receive_json() == {"type": "status", "state": "warming"}
        assert ws.receive_json()["type"] == "ready"
        for _ in range(6):
            ws.send_bytes(speech_frame())
        ws.send_json({"type": "stop"})
        messages = []
        while True:
            message = ws.receive()
            if message["type"] == "websocket.close":
                break
            messages.append(message.get("text") or message.get("bytes"))
    texts = [m for m in messages if isinstance(m, str)]
    assert any('"type":"final"' in t.replace(" ", "") for t in texts)
    assert any('"type":"translation"' in t.replace(" ", "") for t in texts)
    assert any(isinstance(m, bytes) for m in messages)
    assert '"reason":"stopped"' in texts[-1].replace(" ", "")
    assert live_demo.active_sessions() == 0


def test_socket_refuses_other_origins(client):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/demo/live", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_json()
    assert exc.value.code == 4003


def test_socket_refuses_when_switched_off(client, demo_config):
    demo_config["demo"] = dataclasses.replace(DEMO, enabled=False)
    with client.websocket_connect("/ws/demo/live", headers=ORIGIN) as ws:
        assert ws.receive_json()["code"] == "disabled"


def test_socket_refuses_when_busy(client, monkeypatch):
    monkeypatch.setattr(live_demo, "_active_sessions", DEMO.max_sessions)
    with client.websocket_connect("/ws/demo/live", headers=ORIGIN) as ws:
        assert ws.receive_json()["code"] == "busy"


def test_socket_rate_limits_each_address_and_frees_its_slot(client, demo_config):
    demo_config["demo"] = dataclasses.replace(DEMO, sessions_per_ip_per_hour=1)
    with client.websocket_connect("/ws/demo/live", headers=ORIGIN) as ws:
        ws.send_json({**START, "source": "xx"})
        assert ws.receive_json()["code"] == "invalid"
    with client.websocket_connect("/ws/demo/live", headers=ORIGIN) as ws:
        assert ws.receive_json()["code"] == "rate_limited"
    assert live_demo.active_sessions() == 0


def test_socket_ends_the_run_at_the_time_limit(client, demo_config):
    demo_config["demo"] = dataclasses.replace(DEMO, max_session_seconds=0.3)
    with client.websocket_connect("/ws/demo/live", headers=ORIGIN) as ws:
        ws.send_json(START)
        ws.receive_json()
        assert ws.receive_json()["type"] == "ready"
        assert ws.receive_json() == {"type": "done", "reason": "time_limit"}


@pytest.mark.anyio
async def test_warm_up_loads_what_is_not_in_memory_and_reports_it(monkeypatch):
    loaded: set[str] = set()
    loads: list[str] = []

    def load(name):
        loads.append(name)
        loaded.add(name)

    async def fake_synthesize(text, language):
        load("voice")
        return b""

    monkeypatch.setattr(live_demo, "get_whisper_model", lambda name: load(f"whisper:{name}"))
    monkeypatch.setattr(live_demo, "get_model_and_tokenizer", lambda name: load(f"nllb:{name}"))
    monkeypatch.setattr(live_demo, "whisper_loaded", lambda name: f"whisper:{name}" in loaded)
    monkeypatch.setattr(live_demo, "translator_loaded", lambda name: f"nllb:{name}" in loaded)
    monkeypatch.setattr(live_demo.SupertonicTTSProvider, "engine_loaded", classmethod(lambda cls: "voice" in loaded))
    monkeypatch.setattr(live_demo, "_local_synthesize", fake_synthesize)
    monkeypatch.setattr(live_demo, "get_download_progress", lambda name: {"status": "completed"})
    nllb = f"nllb:{settings.live_demo_translation_model}"

    assert not live_demo.models_ready(DEMO)
    await asyncio.gather(live_demo.warm_up(DEMO), live_demo.warm_up(DEMO))
    assert loads == ["whisper:base", nllb, "voice"]
    assert live_demo.models_ready(DEMO)

    # The provider evicted an idle model: the demo is no longer ready and loads it again.
    loaded.discard("whisper:base")
    assert not live_demo.models_ready(DEMO)
    await live_demo.warm_up(DEMO)
    assert loads[3:] == ["whisper:base", nllb, "voice"]
    assert live_demo.models_ready(DEMO)


@pytest.mark.anyio
@pytest.mark.parametrize(("status", "downloads"), [({}, 1), ({"status": "completed"}, 0)])
async def test_warm_up_downloads_the_translation_model_only_when_it_is_missing(monkeypatch, status, downloads):
    """Rooms never download NLLB (#1191), but the demo's own model is the operator's choice and is fetched."""
    order: list[str] = []
    monkeypatch.setattr(live_demo, "models_ready", lambda demo: False)
    monkeypatch.setattr(live_demo, "get_whisper_model", lambda name: None)
    monkeypatch.setattr(live_demo, "get_download_progress", lambda name: status)
    monkeypatch.setattr(live_demo, "trigger_download", lambda name: order.append(f"download:{name}"))
    monkeypatch.setattr(live_demo, "get_model_and_tokenizer", lambda name: order.append(f"load:{name}"))

    async def no_voice(text, language):
        return b""

    monkeypatch.setattr(live_demo, "_local_synthesize", no_voice)

    await live_demo.warm_up(DEMO)

    model = settings.live_demo_translation_model
    assert order == [f"download:{model}"] * downloads + [f"load:{model}"]


@pytest.mark.anyio
async def test_warm_up_waits_for_a_download_an_admin_already_started(monkeypatch):
    """Loading reads only local files, so loading mid-download would refuse the visitor."""
    from portal.translations.providers import local

    model = settings.live_demo_translation_model
    started, release = threading.Event(), threading.Event()
    done: list[str] = []

    def slow_hub(**kwargs):
        if kwargs.get("local_files_only"):
            if not done:
                raise local.LocalEntryNotFoundError("not in the cache")
            return "/cache"
        started.set()
        release.wait(5)
        done.append("downloaded")
        return "/cache"

    def load(name):
        if not done:
            raise local.LocalEntryNotFoundError("half downloaded")

    monkeypatch.setattr("huggingface_hub.snapshot_download", slow_hub)
    monkeypatch.setattr(local, "_download_progress", {})
    monkeypatch.setattr(live_demo, "_DOWNLOAD_POLL_SECONDS", 0.01)
    monkeypatch.setattr(live_demo, "models_ready", lambda demo: False)
    monkeypatch.setattr(live_demo, "get_whisper_model", lambda name: None)
    monkeypatch.setattr(live_demo, "get_model_and_tokenizer", load)

    async def no_voice(text, language):
        return b""

    monkeypatch.setattr(live_demo, "_local_synthesize", no_voice)

    admin_download = asyncio.create_task(asyncio.to_thread(local.trigger_download, model))
    await asyncio.to_thread(started.wait, 5)
    asyncio.get_running_loop().call_later(0.1, release.set)
    await live_demo.warm_up(DEMO)
    await admin_download
    assert done == ["downloaded"]


@pytest.mark.anyio
async def test_with_a_translator_service_warm_up_only_downloads_the_translation_model(monkeypatch):
    """The service loads the model itself, so the portal must neither load it nor wait for it (#1205)."""
    loads: list[str] = []
    status = {}

    def download(name):
        loads.append(f"download:{name}")
        status["status"] = "completed"

    async def fake_synthesize(text, language):
        loads.append("voice")
        return b""

    monkeypatch.setattr(settings, "translator_base_url", "http://translator:8091")
    monkeypatch.setattr(live_demo, "get_whisper_model", lambda name: loads.append(f"whisper:{name}"))
    monkeypatch.setattr(live_demo, "whisper_loaded", lambda name: f"whisper:{name}" in loads)
    monkeypatch.setattr(live_demo.SupertonicTTSProvider, "engine_loaded", classmethod(lambda cls: "voice" in loads))
    monkeypatch.setattr(live_demo, "_local_synthesize", fake_synthesize)
    monkeypatch.setattr(live_demo, "get_download_progress", lambda name: status)
    monkeypatch.setattr(live_demo, "trigger_download", download)
    monkeypatch.setattr(live_demo, "get_model_and_tokenizer", lambda name: loads.append(f"load:{name}"))
    monkeypatch.setattr(live_demo, "translator_loaded", lambda name: False)
    monkeypatch.setattr(live_demo, "check_service", AsyncMock())

    assert not live_demo.models_ready(DEMO)
    await live_demo.warm_up(DEMO)
    once = ["whisper:base", f"download:{settings.live_demo_translation_model}", "voice"]
    assert loads == once
    assert live_demo.models_ready(DEMO)
    await live_demo.warm_up(DEMO)
    assert loads == once


@pytest.mark.anyio
async def test_with_a_translator_service_a_failed_download_still_refuses_the_visitor(monkeypatch):
    monkeypatch.setattr(settings, "translator_base_url", "http://translator:8091")
    monkeypatch.setattr(live_demo, "get_whisper_model", lambda name: None)
    monkeypatch.setattr(live_demo, "get_download_progress", lambda name: {"status": "error"})
    monkeypatch.setattr(live_demo, "trigger_download", lambda name: None)
    monkeypatch.setattr(live_demo, "check_service", AsyncMock())
    with pytest.raises(RuntimeError, match="could not be downloaded"):
        await live_demo.warm_up(DEMO)


@pytest.mark.anyio
async def test_a_stopped_translator_service_refuses_the_visitor_even_with_the_model_downloaded(monkeypatch):
    """Otherwise the demo starts and every translation comes back blank."""
    asked: list[str] = []
    loads: list[str] = []

    def refuse(request):
        asked.append(str(request.url))
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(settings, "translator_base_url", "http://translator:8091")
    monkeypatch.setattr(pg, "shared_http_client", httpx.AsyncClient(transport=httpx.MockTransport(refuse)))
    monkeypatch.setattr(live_demo, "whisper_loaded", lambda name: True)
    monkeypatch.setattr(live_demo.SupertonicTTSProvider, "engine_loaded", classmethod(lambda cls: True))
    monkeypatch.setattr(live_demo, "get_download_progress", lambda name: {"status": "completed"})
    monkeypatch.setattr(live_demo, "get_model_and_tokenizer", lambda name: loads.append(name))

    assert live_demo.models_ready(DEMO)
    with pytest.raises(RuntimeError, match="translator service"):
        await live_demo.warm_up(DEMO)
    assert asked == ["http://translator:8091/healthz"]
    assert loads == []


def test_the_demo_translates_through_the_translator_service_when_one_is_set(monkeypatch):
    monkeypatch.setattr(settings, "translator_base_url", "http://translator:8091")
    monkeypatch.setattr(live_demo, "_translator_instance", None)
    assert isinstance(live_demo._translator(), RemoteTranslationEngine)


# ── Admin page ────────────────────────────────────────────────────────────────


@pytest.fixture
async def admin_http(auto_csrf):
    # Imported here, not at the top: importing the app builds every router and its settings,
    # which the other tests in this module do not need.
    from fastapi_app import app

    configure("sqlite+aiosqlite://")
    await init_db()
    async with get_session() as s:
        admin = await create_user(
            s, email="admin@example.com", display_name="Admin", password_hash=hash_password("x" * 12), is_admin=True
        )
        member = await create_user(
            s, email="member@example.com", display_name="Member", password_hash=hash_password("x" * 12)
        )
    tokens = {
        "admin": create_user_token(user_id=admin.id, email="admin@example.com", is_admin=True),
        "member": create_user_token(user_id=member.id, email="member@example.com", is_admin=False),
    }
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"origin": "http://test"}
    ) as http:
        yield http, tokens
    await dispose()


FORM = {
    "enabled": "on",
    "voice_enabled": "on",
    "whisper_model": "small",
    "max_sessions": "3",
    "max_session_seconds": "90",
    "sessions_per_ip_per_hour": "20",
    "max_targets": "2",
    "glossary": "VoxBento\nkeynote = fr: séance plénière",
    "daily_minutes": "120",
}


@pytest.mark.anyio
async def test_admin_saves_settings_and_the_demo_uses_them(admin_http):
    http, tokens = admin_http
    http.cookies.set("user_token", tokens["admin"])
    page = await http.get("/admin/live-demo/")
    assert page.status_code == 200
    assert 'name="glossary"' in page.text

    saved = await http.post("/admin/live-demo/", data=FORM)
    assert saved.status_code == 303
    assert saved.headers["location"] == "/admin/live-demo/?saved=1"

    live_demo.forget_cached_settings()
    demo = await live_demo.current_settings()
    assert (demo.whisper_model, demo.max_sessions, demo.max_session_seconds, demo.max_targets) == ("small", 3, 90, 2)
    assert [(e.source_term, e.target_language) for e in demo.glossary] == [("VoxBento", "all"), ("keynote", "fr")]

    config = (await http.get("/api/demo/live/config")).json()
    assert config["max_targets"] == 2
    assert {"term": "keynote", "lang": "fr", "translation": "séance plénière"} in config["glossary"]

    off = await http.post("/admin/live-demo/", data={**FORM, "enabled": ""})
    assert off.status_code == 303
    assert (await http.get("/api/demo/live/config")).json() == {"enabled": False}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("max_sessions", "0", "Visitors at once must be between 1 and 20."),
        ("max_session_seconds", "soon", "Time limit must be a whole number."),
        ("whisper_model", "large-v3", "Choose one of the listed speech models."),
        ("glossary", "keynote =", "Glossary: Line 1"),
    ],
)
async def test_admin_form_refuses_bad_values_without_saving(admin_http, field, value, message):
    http, tokens = admin_http
    http.cookies.set("user_token", tokens["admin"])
    response = await http.post("/admin/live-demo/", data={**FORM, field: value})
    assert response.status_code == 400
    assert message in response.text
    live_demo.forget_cached_settings()
    assert (await live_demo.current_settings()).max_sessions == settings.live_demo_max_sessions


@pytest.mark.anyio
async def test_saving_without_supertonic_keeps_the_voice_choice(admin_http, monkeypatch):
    http, tokens = admin_http
    http.cookies.set("user_token", tokens["admin"])
    assert (await http.post("/admin/live-demo/", data=FORM)).status_code == 303
    monkeypatch.setattr(live_demo, "voice_installed", lambda: False)
    page = await http.get("/admin/live-demo/")
    # The checkbox is disabled, so the page carries the saved choice in a hidden field.
    assert '<input type="hidden" name="voice_enabled" value="on" />' in page.text
    async with get_session() as session:
        assert (await session.get(LiveDemoSettings, 1)).voice_enabled is True


@pytest.mark.anyio
async def test_only_admins_reach_the_settings(admin_http):
    http, tokens = admin_http
    http.cookies.set("user_token", tokens["member"])
    assert (await http.get("/admin/live-demo/", follow_redirects=False)).status_code in {302, 303, 403}
    assert (await http.post("/admin/live-demo/", data=FORM, follow_redirects=False)).status_code in {302, 303, 403}
    live_demo.forget_cached_settings()
    assert (await live_demo.current_settings()).whisper_model == settings.live_demo_whisper_model


@pytest.mark.anyio
async def test_admin_can_load_the_models_ahead_of_visitors(admin_http, monkeypatch):
    http, tokens = admin_http
    http.cookies.set("user_token", tokens["admin"])
    warmed = asyncio.Event()

    async def fake_warm_up(demo) -> None:
        warmed.set()

    monkeypatch.setattr(live_demo, "warm_up", fake_warm_up)
    monkeypatch.setattr(live_demo, "models_ready", lambda demo: False)
    response = await http.post("/admin/live-demo/warm-up")
    assert response.status_code == 303
    await asyncio.wait_for(warmed.wait(), 1)


def room(**changes) -> live_demo_ai.DemoAI:
    base = live_demo_ai.DemoAI(
        speech_provider="deepgram",
        speech_model="nova-3",
        translation_provider="openai",
        translation_model="gpt-4o-mini",
        voice_provider="elevenlabs",
        voice="Rachel",
        persona="Calm",
        style="Formal",
        speech_key="dg-key",
        translation_key="oa-key",
        voice_key="el-key",
    )
    return dataclasses.replace(base, **changes)


@pytest.mark.anyio
async def test_room_translation_uses_its_engine_model_key_persona_and_glossary(monkeypatch):
    calls = []

    class FakeEngine:
        async def translate_batch(self, source, targets, texts, context, *, model, api_key=None):
            calls.append((source.code, [t.code for t in targets], texts, context, model, api_key))
            return [[f"{texts[0]} ({t.code})" for t in targets]]

    monkeypatch.setitem(live_demo.TRANSLATION_ENGINES, "openai", FakeEngine())
    engines = live_demo.configured_engines(room())
    request = live_demo.DemoRequest(
        source=lang("en"),
        targets=(lang("fr"),),
        listen=None,
        glossary=(VocabularyEntryInput("keynote", "fr", "plénière"),),
    )
    assert await engines.translate("The keynote.", request, request.targets) == {"fr": "The keynote. (fr)"}
    source, targets, texts, context, model, api_key = calls[0]
    assert (source, targets, model, api_key) == ("en", ["fr"], "gpt-4o-mini", "oa-key")
    assert (context.persona, context.style) == ("Calm", "Formal")
    assert [e.target_term for e in context.vocabulary["fr"]] == ["plénière"]


@pytest.mark.anyio
async def test_room_voice_uses_its_provider_voice_and_key(monkeypatch):
    built = []

    class FakeVoice:
        async def synthesize_stream(self, *, text_chunks, language_code, voice, on_audio):
            async for text in text_chunks:
                built.append((language_code, voice, text))
                await on_audio(b"\x01\x00")

    def fake_get_tts_provider(name, *, deepgram_api_key=None, elevenlabs_api_key=None, elevenlabs_voice_id=""):
        assert elevenlabs_voice_id == "Rachel"
        built.append((name, elevenlabs_api_key))
        return FakeVoice()

    monkeypatch.setattr(live_demo, "get_tts_provider", fake_get_tts_provider)
    engines = live_demo.configured_engines(room())
    assert await engines.synthesize("Bonjour", "fr") == b"\x01\x00"
    assert built == [("elevenlabs", "el-key"), ("fr", "Rachel", "Bonjour")]
    assert live_demo.configured_engines(room(voice_provider=None)).synthesize is None


class FakeStreamingService:
    """Reads the pipe as a room worker's provider reads ffmpeg, and broadcasts like one."""

    sample_rate = 24000

    def __init__(self, messages=(), fail: bool = False):
        self.messages = list(messages)
        self.fail = fail
        self.calls = []
        self.audio = b""

    async def run_stream(
        self, process, language_code, model_variant, config, broadcast_callback, booth_id, room_id=None
    ):
        self.calls.append((language_code, model_variant, config, booth_id, room_id))
        while process.returncode is None:
            data = await process.stdout.read(4096)
            if not data:
                break
            self.audio += data
            while self.messages:
                await broadcast_callback(booth_id, self.messages.pop(0))
        if self.fail:
            raise OSError("service went away")


@pytest.mark.anyio
async def test_room_speech_runs_the_service_as_its_worker_does_and_finishes_the_last_words(monkeypatch):
    service = FakeStreamingService(
        [
            {"type": "caption", "status": "partial", "text": "Welcome to"},
            {"type": "caption", "status": "final", "text": "Welcome to the Summit."},
            "[Audio gap: 1.0s skipped to catch up]",
            {"type": "caption", "status": "final", "text": "You"},
            {"type": "caption", "status": "partial", "text": "Our first speaker"},
        ]
    )
    monkeypatch.setitem(live_demo.SPEECH_PROVIDERS, "deepgram", service)
    fake = FakeEngines()
    engines = dataclasses.replace(live_demo.configured_engines(room()), translate=fake.translate, synthesize=None)
    sent, send_json, send_bytes = collector()
    request = live_demo.parse_start({"source": "en", "targets": ["es"], "names": "Summit"}, DEMO)
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=engines, audio_lead_seconds=FAST)
    session.start()
    for f in frames(10):
        session.push_audio(f)
    await asyncio.wait_for(session.finish(), 2)

    language, model, config, booth_id, room_id = service.calls[0]
    assert (language, model, config.api_key, room_id) == ("en", "nova-3", "dg-key", None)
    assert config.keyterms == ("Summit",) and config.prompt == "Glossary: Summit."
    # One second of 16 kHz audio reaches the service at its own 24 kHz.
    assert len(service.audio) == 10 * 2400 * 2
    finals = [m["text"] for m in sent if isinstance(m, dict) and m["type"] == "final"]
    # The words still being worked on when the audio ended are captioned too.
    assert finals == ["Welcome to the Summit.", "Our first speaker"]
    assert {"type": "notice", "message": "Audio gap: 1.0s skipped to catch up"} in sent
    # Both captions were waiting at once, so translation went straight to the newest.
    assert [m["text"] for m in sent if isinstance(m, dict) and m["type"] == "translation"] == ["Our first speaker [es]"]


@pytest.mark.anyio
async def test_a_failing_room_service_ends_the_try_with_a_message(monkeypatch):
    monkeypatch.setitem(live_demo.SPEECH_PROVIDERS, "deepgram", FakeStreamingService(fail=True))
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen=None)
    session = live_demo.LiveDemoSession(
        request, send_json, send_bytes, engines=live_demo.configured_engines(room()), audio_lead_seconds=FAST
    )
    session.start()
    session.push_audio(speech_frame())
    await asyncio.wait_for(session.finish(), 2)
    assert any(isinstance(m, dict) and m["type"] == "notice" and "speech service stopped" in m["message"] for m in sent)


@pytest.mark.anyio
async def test_cancelling_a_room_try_ends_the_service_s_reader():
    pipe = live_demo.AudioPipe()
    pipe.write(b"\0\0")
    assert pipe.returncode is None
    pipe.close()
    # The service reads what was sent before it "exits".
    assert pipe.returncode is None
    assert await pipe.stdout.read(10) == b"\0\0"
    assert pipe.returncode == 0
    pipe.write(b"late")  # ignored after the end
    assert await pipe.stdout.read(10) == b""


def test_resampling_keeps_duration():
    second = speech_frame() * 10
    assert len(live_demo.resample_pcm(second, 16000, 24000)) == 24000 * 2
    assert live_demo.resample_pcm(second, 16000, 16000) is second


def test_a_room_s_built_in_voice_needs_supertonic_installed(monkeypatch):
    in_room = dataclasses.replace(DEMO, ai_source=live_demo.AI_CUSTOM, ai=room(voice_provider="supertonic"))
    assert in_room.voice
    monkeypatch.setattr(live_demo, "voice_installed", lambda: False)
    assert not in_room.voice
    # A hosted voice does not need the package.
    assert dataclasses.replace(in_room, ai=room()).voice


def test_engines_follow_the_ai_choice():
    assert live_demo.engines_for(DEMO) is live_demo.LOCAL_ENGINES
    in_room = dataclasses.replace(DEMO, ai_source=live_demo.AI_CUSTOM, ai=room())
    assert live_demo.engines_for(in_room).stream is not None


def test_only_built_in_models_need_loading():
    in_room = dataclasses.replace(DEMO, ai_source=live_demo.AI_CUSTOM, ai=room())
    assert live_demo._local_models(in_room) == (None, None, False)
    local_room = dataclasses.replace(
        in_room,
        ai=room(
            speech_provider="local",
            speech_model="small",
            translation_provider="local",
            translation_model="nllb-200-distilled-600M",
            voice_provider="supertonic",
        ),
    )
    assert live_demo._local_models(local_room) == ("small", "nllb-200-distilled-600M", True)


# ── Daily cap ─────────────────────────────────────────────────────────────────


def test_daily_minutes_are_counted_and_reset_each_day(monkeypatch):
    live_demo.record_usage(90)
    assert live_demo.minutes_used_today() == pytest.approx(1.5)
    assert not live_demo.daily_limit_reached(dataclasses.replace(DEMO, daily_minutes=2))
    assert live_demo.daily_limit_reached(dataclasses.replace(DEMO, daily_minutes=1))
    monkeypatch.setattr(live_demo, "_usage_day", live_demo._usage_day.replace(year=2000))
    assert live_demo.minutes_used_today() == 0


def test_socket_refuses_once_today_s_minutes_are_used(client, demo_config):
    demo_config["demo"] = dataclasses.replace(DEMO, daily_minutes=1)
    live_demo.record_usage(61)
    with client.websocket_connect("/ws/demo/live", headers=ORIGIN) as ws:
        assert ws.receive_json()["code"] == "daily_limit"
    assert live_demo.active_sessions() == 0


def test_a_running_try_ends_when_today_s_minutes_run_out(client, demo_config):
    demo_config["demo"] = dataclasses.replace(DEMO, daily_minutes=1)
    live_demo.record_usage(59.95)
    with client.websocket_connect("/ws/demo/live", headers=ORIGIN) as ws:
        ws.send_json(START)
        ws.receive_json()
        assert ws.receive_json()["type"] == "ready"
        ws.send_bytes(speech_frame())
        ws.send_bytes(speech_frame())
        messages = []
        while True:
            message = ws.receive()
            if message["type"] == "websocket.close":
                break
            if message.get("text"):
                messages.append(message["text"])
    assert '"reason":"daily_limit"' in messages[-1].replace(" ", "")


CUSTOM_FORM = {
    **FORM,
    "ai_source": "custom",
    "speech_choice": "deepgram|nova-3",
    "translation_choice": "openai|gpt-4o-mini",
    "voice_provider": "elevenlabs",
    "voice": "Rachel",
    "persona": "Calm",
    "style": "Formal",
}


@pytest.mark.anyio
async def test_independent_settings_keys_and_validation(admin_http):
    http, tokens = admin_http
    http.cookies.set("user_token", tokens["admin"])
    secrets = {"speech_key": "private-speech", "translation_key": "private-translation", "voice_key": "private-voice"}
    response = await http.post("/admin/live-demo/", data={**CUSTOM_FORM, **secrets})
    assert response.status_code == 303
    demo = await live_demo.current_settings()
    assert demo.live and demo.ai.speech_key == secrets["speech_key"]
    assert demo.ai.persona == "Calm" and demo.ai.style == "Formal"
    async with get_session() as session:
        row = await session.get(LiveDemoSettings, 1)
        assert row.encrypted_speech_key != secrets["speech_key"]
        assert decrypt_val(row.encrypted_speech_key) == secrets["speech_key"]
    page = await http.get("/admin/live-demo/")
    assert "Key saved" in page.text and "room_id" not in page.text
    for secret in secrets.values():
        assert (
            secret not in page.text and secret not in str(live_demo.public_config(demo)) and secret not in repr(demo.ai)
        )
    # Blank keys preserve saved credentials; invalid choices change nothing and never echo keys.
    assert (await http.post("/admin/live-demo/", data=CUSTOM_FORM)).status_code == 303
    assert (await live_demo.current_settings()).ai.speech_key == secrets["speech_key"]
    bad = await http.post("/admin/live-demo/", data={**CUSTOM_FORM, **secrets, "speech_choice": "deepgram|invalid"})
    assert bad.status_code == 400 and secrets["speech_key"] not in bad.text
    assert (await live_demo.current_settings()).ai.speech_model == "nova-3"
    assert (await http.post("/admin/live-demo/", data={**CUSTOM_FORM, "speech_key": "replacement"})).status_code == 303
    assert (await live_demo.current_settings()).ai.speech_key == "replacement"
    assert (await http.post("/admin/live-demo/", data={**CUSTOM_FORM, "clear_speech_key": "on"})).status_code == 303
    assert not (await live_demo.current_settings()).live
    assert (await http.post("/admin/live-demo/", data={**CUSTOM_FORM, **secrets})).status_code == 303
    assert (
        await http.post("/admin/live-demo/", data={**CUSTOM_FORM, "speech_choice": "openai|whisper-1"})
    ).status_code == 303
    demo = await live_demo.current_settings()
    assert demo.ai.speech_key is None and not demo.live


@pytest.mark.anyio
async def test_disabled_voice_needs_no_voice_key_and_hosted_languages_are_available(admin_http):
    http, tokens = admin_http
    http.cookies.set("user_token", tokens["admin"])
    response = await http.post(
        "/admin/live-demo/",
        data={
            **CUSTOM_FORM,
            "voice_enabled": "",
            "speech_key": "speech-secret",
            "translation_key": "translation-secret",
        },
    )
    assert response.status_code == 303
    demo = await live_demo.current_settings()
    assert demo.live and not demo.voice
    assert len(live_demo.languages_for(demo)) == len(live_demo.DEMO_LANGUAGES)
    assert not any(language.voice for language in live_demo.languages_for(demo))
    response = await http.post("/admin/live-demo/", data={**CUSTOM_FORM, "voice_key": "voice-secret"})
    assert response.status_code == 303
    demo = await live_demo.current_settings()
    assert {language.code: language for language in live_demo.languages_for(demo)}["th"].voice


@pytest.mark.anyio
@pytest.mark.parametrize("function_id, installed", [("", False), ("function", False), ("", True), ("function", True)])
async def test_nvidia_demo_requires_server_prerequisites(admin_http, monkeypatch, function_id, installed):
    http, tokens = admin_http
    http.cookies.set("user_token", tokens["admin"])
    monkeypatch.setattr(settings, "nvidia_function_id", function_id)
    monkeypatch.setattr(live_demo_ai, "find_spec", lambda _: object() if installed else None)
    response = await http.post(
        "/admin/live-demo/",
        data={
            **CUSTOM_FORM,
            "speech_choice": "nvidia|parakeet-ctc",
            "speech_key": "key",
            "translation_choice": "local|nllb-200-distilled-600M",
            "voice_enabled": "",
        },
    )
    assert response.status_code == 303
    demo = await live_demo.current_settings()
    assert demo.live == bool(function_id and installed)
    assert ("NVIDIA_FUNCTION_ID" in (demo.problem or "")) == (not function_id)
    assert ("nvidia-riva-client" in (demo.problem or "")) == (not installed)


@pytest.mark.anyio
async def test_shared_daily_allowance_is_reserved_before_forwarding():
    live_demo.record_usage(59.95)
    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen=None)
    a = live_demo.LiveDemoSession(
        request,
        send_json,
        send_bytes,
        engines=live_demo.configured_engines(room()),
        daily_minutes=1,
        audio_lead_seconds=FAST,
    )
    b = live_demo.LiveDemoSession(
        request,
        send_json,
        send_bytes,
        engines=live_demo.configured_engines(room()),
        daily_minutes=1,
        audio_lead_seconds=FAST,
    )
    a.push_audio(speech_frame())
    b.push_audio(speech_frame())
    assert a._received == 1600  # Only the remaining 50 ms, on a whole-sample boundary.
    assert b._received == 0
    assert live_demo.minutes_used_today() == pytest.approx(1)
    assert live_demo.daily_limit_reached(dataclasses.replace(DEMO, daily_minutes=1))


@pytest.mark.anyio
async def test_stream_programming_errors_propagate_from_finish():
    async def broken(*_):
        raise TypeError("adapter bug")

    sent, send_json, send_bytes = collector()
    request = live_demo.DemoRequest(source=lang("en"), targets=(lang("es"),), listen=None)
    engines = dataclasses.replace(live_demo.configured_engines(room()), stream=broken)
    session = live_demo.LiveDemoSession(request, send_json, send_bytes, engines=engines)
    session.start()
    with pytest.raises(TypeError, match="adapter bug"):
        await session.finish()
    assert not any(m.get("type") == "notice" for m in sent)


@pytest.mark.parametrize(
    ("words", "no_speech_prob", "expected"),
    [
        ([(" Voxbento,", 2.0)], 0.5, ""),
        ([(" Voxbento,", 2.0)], 0.02, "Voxbento,"),
        ([(" Hello", 1.5), (" Voxbento", 2.0)], 0.5, "Hello Voxbento"),
        # The first word is in the overlap, so only the echoed term is left.
        ([(" Hello", 0.5), (" Voxbento", 2.0)], 0.5, ""),
    ],
)
def test_local_whisper_drops_prompt_echoes(monkeypatch, words, no_speech_prob, expected):
    segment = SimpleNamespace(
        text="".join(word for word, _ in words),
        words=[SimpleNamespace(word=word, end=end) for word, end in words],
        no_speech_prob=no_speech_prob,
    )
    model = SimpleNamespace(transcribe=lambda *args, **kwargs: ([segment], None))
    monkeypatch.setattr(local, "get_model", lambda size: model)

    text = local.LocalProvider()._run_inference(
        np.zeros(1, np.float32), "en", "base", None, "Glossary: Voxbento.", overlap_seconds=1.0
    )

    assert text == expected
