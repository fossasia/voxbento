"""Glossary terms for speech recognition (#1164)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from portal.database import get_session
from portal.models import AIVocabularyEntry, DBBooth, Event, Room
from portal.transcription import vocabulary
from portal.transcription.aggregator import CaptionAggregator
from portal.transcription.providers import local, openai
from portal.transcription.providers.base import ProviderConfig
from portal.transcription.providers.local import LocalProvider
from portal.transcription.vocabulary import MAX_TERMS_CHARS, clean_term, load_vocabulary_terms, select_terms


@pytest.fixture
async def setup_db():
    from portal.database import configure, dispose, init_db

    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def entry(term: str, *, id: int = 0, priority: int = 0, room_id=None, booth_id=None, language="all"):
    return AIVocabularyEntry(
        id=id,
        event_id=1,
        room_id=room_id,
        booth_id=booth_id,
        source_term=term,
        target_language=language,
        target_term=term,
        priority=priority,
    )


# ── select_terms: pure ───────────────────────────────────────────────────


def test_clean_term_is_one_plain_line():
    assert clean_term("  Media\nMTX \t") == "Media MTX"
    assert clean_term("a\x00b\x07c") == "a b c"
    assert clean_term("Smith, John") == "Smith John"
    assert clean_term(",,") == ""


def test_select_terms_puts_high_priority_first_then_booth_over_room_over_event():
    entries = [
        entry("event-low", id=1, priority=5),
        entry("room", id=2, priority=5, room_id=7),
        entry("booth", id=3, priority=5, room_id=7, booth_id=9),
        entry("event-high", id=4, priority=95),
        entry("event-mid", id=5, priority=50),
    ]

    assert select_terms(entries, room_id=7, booth_id=9) == ("event-high", "booth", "room", "event-mid", "event-low")


def test_select_terms_keeps_a_term_once_whatever_its_case_or_target_language():
    entries = [
        entry("MediaMTX", id=1, language="de"),
        entry("mediamtx", id=2, language="fr"),
        entry("MEDIAMTX", id=3),
    ]

    assert len(select_terms(entries, room_id=None, booth_id=None)) == 1


def test_select_terms_booth_spelling_beats_a_high_priority_event_spelling():
    entries = [
        entry("Mediamtx", id=1, priority=95),
        entry("MediaMTX", id=2, priority=5, room_id=7, booth_id=9),
    ]

    assert select_terms(entries, room_id=7, booth_id=9) == ("MediaMTX",)


def test_select_terms_drops_terms_that_are_empty_after_cleaning():
    entries = [entry("  ", id=1), entry(",", id=2), entry("Eventyay", id=3)]

    assert select_terms(entries, room_id=None, booth_id=None) == ("Eventyay",)


def test_select_terms_stays_within_the_length_cap_once_joined():
    entries = [entry("x" * 90 + str(i), id=i, priority=1000 - i) for i in range(50)]

    terms = select_terms(entries, room_id=None, booth_id=None)

    assert 0 < len(terms) < 50
    assert len(", ".join(terms)) <= MAX_TERMS_CHARS
    # The most important terms are the ones that survive.
    assert terms[0].endswith("0") and terms[0].startswith("x")


def test_select_terms_skips_a_term_that_does_not_fit_and_keeps_shorter_ones():
    # Four long high-priority terms: three fit in 400 characters, the fourth does not.
    long_terms = [entry(chr(ord("a") + i) * 120, id=i, priority=100 - i) for i in range(4)]
    short_terms = [entry(f"T{i}", id=10 + i, priority=50 - i) for i in range(30)]

    terms = select_terms(long_terms + short_terms, room_id=None, booth_id=None)

    assert terms[:3] == ("a" * 120, "b" * 120, "c" * 120)
    assert "d" * 120 not in terms
    # The short terms after the one that did not fit still use the 36 characters left: 9 x len("Tn, ").
    assert terms[3:] == tuple(f"T{i}" for i in range(9))
    assert len(", ".join(terms)) == MAX_TERMS_CHARS


def test_select_terms_with_nothing_gives_no_terms():
    assert select_terms([], room_id=None, booth_id=None) == ()


# ── load_vocabulary_terms: the database ──────────────────────────────────


async def seed_event_with_glossary():
    async with get_session() as session:
        event = Event(slug="glossary-event", display_name="Glossary Event")
        other_event = Event(slug="other-event", display_name="Other Event")
        session.add_all([event, other_event])
        await session.flush()
        room = Room(event_id=event.id, display_name="Main Hall")
        other_room = Room(event_id=event.id, display_name="Side Room")
        session.add_all([room, other_room])
        await session.flush()
        fr = DBBooth(event_id=event.id, room_id=room.id, language_code="fr", language_name="French")
        de = DBBooth(event_id=event.id, room_id=room.id, language_code="de", language_name="German")
        session.add_all([fr, de])
        await session.flush()
        session.add_all(
            [
                AIVocabularyEntry(event_id=event.id, source_term="Eventyay", target_term="Eventyay", priority=50),
                AIVocabularyEntry(event_id=event.id, room_id=room.id, source_term="MediaMTX", target_term="x"),
                AIVocabularyEntry(
                    event_id=event.id, room_id=room.id, booth_id=fr.id, source_term="Cabine", target_term="x"
                ),
                AIVocabularyEntry(
                    event_id=event.id, room_id=room.id, booth_id=de.id, source_term="Kabine", target_term="x"
                ),
                AIVocabularyEntry(event_id=event.id, room_id=other_room.id, source_term="SideRoom", target_term="x"),
                AIVocabularyEntry(event_id=other_event.id, source_term="Elsewhere", target_term="x"),
            ]
        )
        return SimpleNamespace(event=event, room=room, other_room=other_room)


@pytest.mark.anyio
async def test_a_booth_gets_event_room_and_its_own_terms_only(setup_db):
    seeded = await seed_event_with_glossary()

    terms = await load_vocabulary_terms("glossary-event", seeded.room.id, "fr")

    assert set(terms) == {"Eventyay", "MediaMTX", "Cabine"}
    # Booth entries rank above room entries, and the priority-50 event entry ranks last or first by priority only.
    assert terms.index("Cabine") < terms.index("MediaMTX")


@pytest.mark.anyio
async def test_the_scan_limit_drops_event_rows_before_a_booth_row(setup_db, monkeypatch):
    seeded = await seed_event_with_glossary()
    async with get_session() as session:
        booth_id = await session.scalar(
            select(DBBooth.id).where(DBBooth.room_id == seeded.room.id, DBBooth.language_code == "fr")
        )
        session.add_all(
            [
                AIVocabularyEntry(event_id=seeded.event.id, source_term=f"Filler{i}", target_term="x", priority=50)
                for i in range(5)
            ]
            + [
                AIVocabularyEntry(
                    event_id=seeded.event.id,
                    room_id=seeded.room.id,
                    booth_id=booth_id,
                    source_term="BoothLow",
                    target_term="x",
                    priority=5,
                )
            ]
        )
    monkeypatch.setattr(vocabulary, "MAX_ENTRIES_SCANNED", 3)

    terms = await load_vocabulary_terms("glossary-event", seeded.room.id, "fr")

    assert "BoothLow" in terms
    assert "Cabine" in terms


@pytest.mark.anyio
async def test_many_high_priority_event_rows_cannot_push_out_a_booth_override(setup_db, monkeypatch):
    """The scan limit must keep the entry that would win the de-duplication (#1164)."""
    seeded = await seed_event_with_glossary()
    async with get_session() as session:
        booth_id = await session.scalar(
            select(DBBooth.id).where(DBBooth.room_id == seeded.room.id, DBBooth.language_code == "fr")
        )
        session.add_all(
            [
                AIVocabularyEntry(event_id=seeded.event.id, source_term=f"Hp{i}", target_term="x", priority=95)
                for i in range(4)
            ]
        )
        await session.flush()
        # Added last, so the highest id: with the old high-priority-first scan order this event row was
        # kept while the booth row that should replace it was cut off.
        session.add_all(
            [
                AIVocabularyEntry(event_id=seeded.event.id, source_term="VOXBENTO", target_term="x", priority=95),
                AIVocabularyEntry(
                    event_id=seeded.event.id,
                    room_id=seeded.room.id,
                    booth_id=booth_id,
                    source_term="VoxBento",
                    target_term="x",
                    priority=5,
                ),
            ]
        )
    monkeypatch.setattr(vocabulary, "MAX_ENTRIES_SCANNED", 4)

    terms = await load_vocabulary_terms("glossary-event", seeded.room.id, "fr")

    assert "VoxBento" in terms
    assert "VOXBENTO" not in terms


@pytest.mark.anyio
async def test_the_floor_has_no_booth_so_it_gets_event_and_room_terms(setup_db):
    seeded = await seed_event_with_glossary()

    terms = await load_vocabulary_terms("glossary-event", seeded.room.id, "floor")

    assert set(terms) == {"Eventyay", "MediaMTX"}


@pytest.mark.anyio
async def test_incomplete_case_guards_keep_hints_without_rewriting_captions(setup_db, monkeypatch):
    seeded = await seed_event_with_glossary()
    monkeypatch.setattr(vocabulary, "MAX_ENTRIES_SCANNED", 1)
    async with get_session() as session:
        for term in ("US", "UK"):
            session.add(
                AIVocabularyEntry(event_id=seeded.event.id, source_term=term, target_term=term, case_sensitive=True)
            )

    snapshot = await vocabulary.load_speech_vocabulary("glossary-event", seeded.room.id, "floor")
    assert snapshot.terms == snapshot.keyterms == ("MediaMTX",)
    assert vocabulary.CaptionSpelling(snapshot).correct("mediamtx") == "mediamtx"


@pytest.mark.anyio
@pytest.mark.parametrize("scan_limit", [3, 4])
async def test_exact_case_in_one_target_blocks_caption_correction_across_targets(setup_db, monkeypatch, scan_limit):
    # Both room rows and Eventyay rank ahead of the case-sensitive event row.
    monkeypatch.setattr(vocabulary, "MAX_ENTRIES_SCANNED", scan_limit)
    seeded = await seed_event_with_glossary()
    async with get_session() as session:
        session.add_all(
            [
                AIVocabularyEntry(
                    event_id=seeded.event.id,
                    source_term="US",
                    target_language="de",
                    target_term="USA",
                    case_sensitive=True,
                ),
                AIVocabularyEntry(
                    event_id=seeded.event.id,
                    room_id=seeded.room.id,
                    source_term="US",
                    target_language="fr",
                    target_term="États-Unis",
                    case_sensitive=False,
                ),
            ]
        )

    snapshot = await vocabulary.load_speech_vocabulary("glossary-event", seeded.room.id, "floor")
    assert snapshot.terms.count("US") == snapshot.keyterms.count("US") == 1
    spelling = vocabulary.CaptionSpelling(snapshot)
    assert spelling.correct("join us at eventyay in the US") == "join us at Eventyay in the US"


@pytest.mark.parametrize(
    ("term", "name", "text", "expected"),
    [
        ("ios", "iOS开发", "ios开发", "ios开发"),
        ("ios", "开发iOS", "开发ios", "开发ios"),
        ("US", "İUS", "İus", "İUS"),
        ("I", "İSTAN", "İstan", "İSTAN"),
    ],
)
def test_sensitive_caption_boundaries_across_languages(term, name, text, expected):
    protected = entry(term, language="de")
    protected.case_sensitive = True
    protected.match_type = "phrase"
    snapshot = vocabulary.speech_vocabulary([protected, entry(name, language="fr")])
    assert vocabulary.CaptionSpelling(snapshot).correct(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("欢迎使用voxbento平台", "欢迎使用VoxBento平台"),
        ("これはvoxbentoです", "これはVoxBentoです"),
        ("ใช้voxbentoที่นี่", "ใช้VoxBentoที่นี่"),
        ("foo barx and foo bar", "Foo barx and Foo Bar"),
        ("xvoxbento voxbento2 voxbento_ voxbentó", "xvoxbento voxbento2 voxbento_ voxbentó"),
    ],
)
def test_caption_spelling_selects_longest_whole_match(text, expected):
    snapshot = vocabulary.speech_vocabulary([entry("VoxBento"), entry("Foo"), entry("Foo Bar")])
    assert vocabulary.CaptionSpelling(snapshot).correct(text) == expected


def test_sensitive_caption_terms_only_protect_whole_words():
    protected = entry("US")
    protected.case_sensitive = True
    snapshot = vocabulary.speech_vocabulary([protected, entry("Bus Stop"), entry("USB"), entry("US Open")])
    spelling = vocabulary.CaptionSpelling(snapshot)
    assert spelling.correct("Straße: bus stop, usb, watch us open!") == "Straße: Bus Stop, USB, watch us open!"


@pytest.mark.parametrize(
    ("sensitive", "name", "phrase"),
    [
        ("US", "US Open", "watch us open the package"),
        ("US Open", "US", "watch us open the package"),
        ("Watch US", "US Open", "watch us open the package"),
    ],
)
def test_caption_spelling_protects_overlapping_sensitive_terms(sensitive, name, phrase):
    protected = entry(sensitive)
    protected.case_sensitive = True
    snapshot = vocabulary.speech_vocabulary([protected, entry(name), entry("VoxBento")])
    spelling = vocabulary.CaptionSpelling(snapshot)
    assert spelling.correct(f"Straße: {phrase} at voxbento") == f"Straße: {phrase} at VoxBento"


@pytest.mark.anyio
async def test_switching_the_glossary_off_gives_no_terms(setup_db):
    seeded = await seed_event_with_glossary()
    async with get_session() as session:
        room = await session.get(Room, seeded.room.id)
        room.floor_ai_vocabulary_enabled = False

    assert await load_vocabulary_terms("glossary-event", seeded.room.id, "fr") == ()


@pytest.mark.anyio
async def test_missing_room_or_a_room_from_another_event_gives_no_terms(setup_db):
    seeded = await seed_event_with_glossary()

    assert await load_vocabulary_terms("glossary-event", None, "fr") == ()
    assert await load_vocabulary_terms("glossary-event", 999999, "fr") == ()
    assert await load_vocabulary_terms("other-event", seeded.room.id, "fr") == ()
    assert await load_vocabulary_terms("no-such-event", seeded.room.id, "fr") == ()


@pytest.mark.anyio
async def test_a_failed_lookup_means_no_terms_not_a_failed_worker(monkeypatch):
    async def broken(*_args):
        raise OperationalError("select", {}, Exception("database is locked"))

    monkeypatch.setattr(vocabulary, "_lookup_terms", broken)

    assert await load_vocabulary_terms("glossary-event", 1, "fr") == ()


@pytest.mark.anyio
async def test_a_slow_lookup_times_out_into_no_terms(monkeypatch):
    async def slow(*_args):
        await asyncio.sleep(5)

    monkeypatch.setattr(vocabulary, "_lookup_terms", slow)
    monkeypatch.setattr(vocabulary, "VOCABULARY_LOOKUP_TIMEOUT", 0.01)

    assert await load_vocabulary_terms("glossary-event", 1, "fr") == ()


@pytest.mark.anyio
async def test_an_unexpected_error_means_no_terms_and_is_logged(monkeypatch, caplog):
    async def bug(*_args):
        raise TypeError("a bug")

    monkeypatch.setattr(vocabulary, "_lookup_terms", bug)

    assert await load_vocabulary_terms("glossary-event", 1, "fr") == ()
    assert "Unexpected error reading the glossary for room 1" in caplog.text
    assert "TypeError: a bug" in caplog.text  # the traceback is kept, so the bug can still be found


@pytest.mark.anyio
async def test_cancellation_is_not_swallowed(monkeypatch):
    async def cancelled(*_args):
        raise asyncio.CancelledError

    monkeypatch.setattr(vocabulary, "_lookup_terms", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await load_vocabulary_terms("glossary-event", 1, "fr")


# ── local Whisper ────────────────────────────────────────────────────────


class OneTokenPerCharacter:
    """Stands in for Whisper's tokenizer: every character is one token."""

    def encode(self, text, add_special_tokens=True):
        return SimpleNamespace(ids=list(range(len(text))))


def segment(text: str, compression_ratio: float = 1.2, avg_logprob: float = -0.3, no_speech_prob: float = 0.01):
    return SimpleNamespace(
        text=text,
        words=None,
        compression_ratio=compression_ratio,
        avg_logprob=avg_logprob,
        no_speech_prob=no_speech_prob,
    )


class FakeModel:
    def __init__(self, max_length: int = 448, results: list[list] | None = None):
        self.calls: list[dict] = []
        self.max_length = max_length
        self.hf_tokenizer = OneTokenPerCharacter()
        self.results = results or []

    def transcribe(self, audio, **kwargs):
        self.calls.append(kwargs)
        return iter(self.results.pop(0) if self.results else []), None


@pytest.fixture(autouse=True)
def fresh_hotwords_cache():
    # The fitted hotwords are cached per model size and terms; each test brings its own fake model.
    local._hotwords.cache_clear()


def run_inference(monkeypatch, terms=(), model=None):
    model = model or FakeModel()
    monkeypatch.setattr("portal.transcription.providers.local.get_model", lambda _size: model)
    LocalProvider()._run_inference(np.zeros(16000, dtype=np.float32), "en", "base", None, terms=terms)
    return model.calls[0]


def test_whisper_gets_the_terms_as_hotwords(monkeypatch):
    call = run_inference(monkeypatch, ("MediaMTX", "Eventyay"))

    assert call["hotwords"] == "MediaMTX, Eventyay"
    assert call["condition_on_previous_text"] is False


def test_hotwords_drop_whole_terms_from_the_end_to_fit_whispers_token_limit(monkeypatch, caplog):
    # max_length 30 keeps 30 // 2 - 1 = 14 hotword tokens, like faster-whisper's get_prompt.
    model = FakeModel(max_length=30)

    with caplog.at_level("WARNING", logger="portal.transcription.providers.local"):
        call = run_inference(monkeypatch, ("Eventyay", "MediaMTX", "VoxBento"), model=model)

    # " Eventyay, MediaMTX" is 19 tokens, so only the first (most important) term is kept, whole.
    assert call["hotwords"] == "Eventyay"
    assert "using the first 1 of 3 terms" in caplog.text


def test_hotwords_that_fit_are_passed_unchanged_without_a_warning(monkeypatch, caplog):
    with caplog.at_level("WARNING", logger="portal.transcription.providers.local"):
        call = run_inference(monkeypatch, ("Eventyay", "MediaMTX"))

    assert call["hotwords"] == "Eventyay, MediaMTX"
    assert caplog.text == ""


def test_hotwords_are_left_out_when_not_even_one_term_fits(monkeypatch):
    call = run_inference(monkeypatch, ("Eventyay",), model=FakeModel(max_length=8))

    assert "hotwords" not in call


def test_without_terms_whisper_is_called_exactly_as_before(monkeypatch):
    without = run_inference(monkeypatch)
    empty = run_inference(monkeypatch, ())

    assert "hotwords" not in without
    assert without == empty
    assert without == {
        "beam_size": 5,
        "vad_filter": True,
        "language": "en",
        "word_timestamps": True,
        "compression_ratio_threshold": 2.4,
        "no_speech_threshold": 0.6,
        "log_prob_threshold": -1.0,
        "condition_on_previous_text": False,
        "initial_prompt": None,
    }


def test_the_glossary_gets_one_pass_without_temperature_fallback(monkeypatch):
    model = FakeModel(results=[[segment("Welcome to MediaMTX")]])
    monkeypatch.setattr("portal.transcription.providers.local.get_model", lambda _size: model)

    text = LocalProvider()._run_inference(np.zeros(16000, dtype=np.float32), "en", "base", None, terms=("MediaMTX",))

    assert text == "Welcome to MediaMTX"
    assert len(model.calls) == 1
    assert model.calls[0]["temperature"] == 0.0


@pytest.mark.parametrize(
    "rejected",
    [
        segment("流媒体服务器1, 流媒体服务器1, 流媒体服务器1, 流媒体服务器1", compression_ratio=3.1),
        segment("Media MTX words", avg_logprob=-1.4),
    ],
    ids=["looping on the terms", "low confidence"],
)
def test_a_chunk_whisper_rejects_with_the_glossary_is_transcribed_without_it(monkeypatch, caplog, rejected):
    # A long non-Latin glossary can make Whisper repeat the hotwords. Its temperature fallback then
    # retried the loop, stalling one chunk for 20 s or more (#1164); now the chunk is redone without terms.
    model = FakeModel(results=[[segment("Welcome to"), rejected], [segment("Welcome to the streaming server")]])
    monkeypatch.setattr("portal.transcription.providers.local.get_model", lambda _size: model)

    with caplog.at_level("INFO", logger="portal.transcription.providers.local"):
        text = LocalProvider()._run_inference(
            np.zeros(16000, dtype=np.float32), "en", "base", None, terms=("流媒体服务器1",)
        )

    assert text == "Welcome to the streaming server"
    with_terms, without_terms = model.calls
    assert with_terms["hotwords"] == "流媒体服务器1"
    assert without_terms == run_inference(monkeypatch)  # exactly the call made with the glossary off
    assert "transcribing it without them" in caplog.text


def test_silence_with_the_glossary_is_not_transcribed_again(monkeypatch):
    model = FakeModel(results=[[segment("", avg_logprob=-1.5, no_speech_prob=0.9)]])
    monkeypatch.setattr("portal.transcription.providers.local.get_model", lambda _size: model)

    LocalProvider()._run_inference(np.zeros(16000, dtype=np.float32), "en", "base", None, terms=("MediaMTX",))

    assert len(model.calls) == 1


@pytest.mark.anyio
async def test_process_chunk_hands_the_config_terms_to_whisper(monkeypatch):
    seen = {}

    def fake_inference(self, audio, language, model, booth_state, prompt=None, overlap_seconds=1.0, terms=()):
        seen["terms"] = terms
        return ""

    monkeypatch.setattr(LocalProvider, "_run_inference", fake_inference)

    await LocalProvider().process_chunk(b"\x00" * 3200, "en", "base", ProviderConfig(api_key=None, terms=("MediaMTX",)))
    assert seen["terms"] == ("MediaMTX",)

    await LocalProvider().process_chunk(b"\x00" * 3200, "en", "base", ProviderConfig(api_key=None))
    assert seen["terms"] == ()


@pytest.mark.anyio
async def test_caption_spelling_only_changes_whole_names_before_publication():
    sensitive = entry("PyCon")
    sensitive.case_sensitive = True
    snapshot = vocabulary.speech_vocabulary(
        [sensitive, entry("AI"), entry("AI Lab"), entry("VoxBento"), entry("normal")]
    )
    broadcast = AsyncMock()
    captions = CaptionAggregator(broadcast, vocabulary=snapshot)
    raw = "Normal ai lab said pycon, voxbento! voxbentos VOX BENTO aí"
    expected = "Normal AI Lab said pycon, VoxBento! voxbentos VOX BENTO aí"
    await captions.handle_partial("demo", raw)
    await captions.handle_final("demo", raw)
    assert [call.args[1]["text"] for call in broadcast.await_args_list] == [expected, expected]


@pytest.mark.anyio
async def test_openai_keeps_the_plain_caption_when_the_prompt_is_refused(monkeypatch):
    client = MagicMock()
    accepted = MagicMock(status_code=200)
    accepted.json.return_value = {"text": "Hello"}
    refused = MagicMock(status_code=400)
    refused.raise_for_status.side_effect = RuntimeError("400 Bad Request")
    client.post = AsyncMock(side_effect=lambda *_, data, **__: refused if "prompt" in data else accepted)
    monkeypatch.setattr(openai, "get_http_client", lambda: client)
    config = ProviderConfig("test", prompt="Glossary: MediaMTX, Eventyay.", keyterms=("MediaMTX", "Eventyay"))
    speech = (np.sin(np.arange(openai.OpenAIProvider.sample_rate) / 3) * 8000).astype(np.int16).tobytes()
    text = await openai.OpenAIProvider().process_chunk(speech, "en", "whisper-1", config)
    assert text == "Hello"
    prompted, plain = sorted(client.post.await_args_list, key=lambda call: "prompt" not in call.kwargs["data"])
    assert prompted.kwargs["data"]["prompt"] == "Glossary: MediaMTX, Eventyay."
    assert plain.kwargs["data"] == {"model": "whisper-1", "language": "en"}
    assert prompted.kwargs["files"] == plain.kwargs["files"]


def test_caption_spelling_is_bounded_independently_of_prompt_and_keyterms():
    entries = [entry(f"ProductName{i:03d}") for i in range(101)]
    snapshot = vocabulary.speech_vocabulary(entries)
    assert len(snapshot.spellings) == 100
    assert len(snapshot.keyterms) == 101
    assert len(", ".join(snapshot.terms)) <= MAX_TERMS_CHARS
    long_names = vocabulary.speech_vocabulary([entry("A" * 99 + str(i)) for i in range(100)])
    assert sum(map(len, long_names.spellings)) <= 2000
