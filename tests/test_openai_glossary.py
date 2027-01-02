"""The event glossary reaches OpenAI captions as the transcription prompt (#1168)."""

from __future__ import annotations

import asyncio
import itertools
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
import websockets
from sqlalchemy.exc import OperationalError

import portal.globals as pg
from portal.database import configure, dispose, get_session, init_db
from portal.live_demo import AudioPipe
from portal.models import AIVocabularyEntry, DBBooth, Event, Room
from portal.transcription import worker
from portal.transcription.providers import base
from portal.transcription.providers import openai as stt
from portal.transcription.providers.base import ProviderConfig
from portal.transcription.vocabulary import SpeechVocabulary

CHUNK = 24000 * 2 * 3  # one 3 s request at OpenAI's 24 kHz
#: 100 ms of a speaking level, and room noise below it.
SPEECH = np.full(2400, 3000, dtype=np.int16).tobytes()
rng = np.random.default_rng(1)
ROOM_NOISE = rng.normal(0, 300, 72000).astype(np.int16).tobytes()
#: Speech at about -45 dBFS, a quiet microphone, and a hiss well below any speaking level.
QUIET_SPEECH = (185 * np.sin(np.arange(72000) / 8)).astype(np.int16).tobytes()
FAINT_HISS = rng.normal(0, 20, 72000).astype(np.int16).tobytes()


@pytest.fixture
async def db():
    # Captions of a room are saved, so every stream here needs a database of its own.
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


# ── The prompt ───────────────────────────────────────────────────────────


def test_no_terms_give_no_prompt():
    assert stt.glossary_prompt([]) is None
    assert stt.glossary_prompt(["", " \n "]) is None


def test_the_prompt_lists_the_terms_in_order():
    assert stt.glossary_prompt(["Eventyay", "Media\nMTX", "eventyay"]) == "Glossary: Eventyay, Media MTX."


@pytest.mark.parametrize(
    "term",
    ["Productname", "X.Y.Z", "語音翻譯會議", "การประชุมนานาชาติ", "सम्मेलन", "\U0001f600\U0001f389"],
)
def test_a_long_glossary_is_trimmed_to_whispers_limit_in_any_script(term):
    prompt = stt.glossary_prompt([f"{term}{n:03}" for n in range(200)])
    assert prompt.startswith("Glossary: ") and prompt.endswith(".")
    # At most 224 bytes, so at most 224 Whisper tokens whatever the script.
    assert len(prompt.encode()) <= stt.MAX_PROMPT_BYTES
    # Trimming drops the least important terms, never the first.
    assert prompt.startswith(f"Glossary: {term}000")


def test_a_term_that_does_not_fit_is_skipped_and_shorter_ones_still_go_in():
    prompt = stt.glossary_prompt(["x" * 150, "y" * 150, "VoxBento"])
    assert prompt == f"Glossary: {'x' * 150}, VoxBento."


# ── Batch path (whisper-1) ───────────────────────────────────────────────


@pytest.fixture
def requests():
    """The real multipart requests the provider sends, answered like OpenAI does."""
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"text": "Welcome to Eventyay."})

    pg.shared_http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    yield sent
    pg.shared_http_client = None


def _fields(request: httpx.Request) -> dict[str, str]:
    """The form fields of a multipart request, without the audio file."""
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    fields = {}
    for part in request.content.split(b"--" + boundary):
        head, _, body = part.partition(b"\r\n\r\n")
        if b'name="' in head and b"filename=" not in head:
            name = head.split(b'name="')[1].split(b'"')[0].decode()
            fields[name] = body.rstrip(b"\r\n").decode()
    return fields


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_process_chunk_sends_the_prompt_from_the_config(requests):
    config = ProviderConfig("key", prompt="Glossary: Eventyay.")
    assert await stt.OpenAIProvider().process_chunk(SPEECH, "en", "whisper-1", config) == "Welcome to Eventyay."
    # The same chunk with the prompt and without it, to check the prompt did not change what was said.
    assert sorted((_fields(r) for r in requests), key=len) == [
        {"model": "whisper-1", "language": "en"},
        {"model": "whisper-1", "language": "en", "prompt": "Glossary: Eventyay."},
    ]


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_process_chunk_without_a_prompt_sends_the_same_fields_as_before(requests):
    # Silence too, as before: the silence check only comes with a prompt.
    await stt.OpenAIProvider().process_chunk(b"\x00" * 3200, "en", "whisper-1", ProviderConfig("key"))
    assert _fields(requests[0]) == {"model": "whisper-1", "language": "en"}


@pytest.mark.anyio
@pytest.mark.parametrize("audio", [b"", b"\x00" * 144000, FAINT_HISS], ids=["empty", "silence", "faint hiss"])
async def test_a_chunk_without_sound_is_not_sent_with_a_prompt(requests, audio):
    # Whisper would answer it with "Thank you for watching!" because of the prompt.
    config = ProviderConfig("key", prompt="Glossary: Eventyay.")
    assert await stt.OpenAIProvider().process_chunk(audio, "en", "whisper-1", config) == ""
    assert requests == []


@pytest.mark.anyio
@pytest.mark.parametrize("audio", [QUIET_SPEECH, ROOM_NOISE], ids=["quiet speaker", "room noise"])
async def test_a_quiet_chunk_is_still_sent_with_a_prompt(requests, audio):
    # A quiet microphone must keep its captions; noise goes through the checks on the two answers.
    config = ProviderConfig("key", prompt="Glossary: Eventyay.")
    await stt.OpenAIProvider().process_chunk(audio, "en", "whisper-1", config)
    assert len(requests) == 2


@pytest.mark.anyio
async def test_a_short_word_in_a_quiet_chunk_is_still_sent(requests):
    config = ProviderConfig("key", prompt="Glossary: Eventyay.")
    chunk = bytes(72000) + SPEECH + bytes(72000 - len(SPEECH)) + b"\x01"  # odd length, as a cut read can be
    await stt.OpenAIProvider().process_chunk(chunk, "en", "whisper-1", config)
    assert len(requests) == 2


@pytest.mark.anyio
async def test_quiet_speech_in_a_short_last_chunk_is_still_sent(requests):
    # 100 ms of speech just above silence, then 50 ms of silence: the end of a stream.
    word = np.tile(np.array([65, -65], dtype=np.int16), 1200).tobytes()
    config = ProviderConfig("key", prompt="Glossary: Eventyay.")
    await stt.OpenAIProvider().process_chunk(word + bytes(2400), "en", "whisper-1", config)
    assert len(requests) == 2


@pytest.fixture
def answers():
    """Answer a prompted request with ``answers["prompted"]`` and a plain one with ``answers["plain"]``."""
    replies = {"prompted": "", "plain": "", "sent": []}

    def answer(request: httpx.Request) -> httpx.Response:
        fields = _fields(request)
        replies["sent"].append(fields)
        return httpx.Response(200, json={"text": replies["prompted" if "prompt" in fields else "plain"]})

    pg.shared_http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    yield replies
    pg.shared_http_client = None


THREE_SECONDS_OF_SPEECH = SPEECH * 30
TERMS = (
    "VoxBento",
    "MediaMTX",
    "Jitsi",
    "Eventyay",
    "Arnav Angarkar",
    "Hong Phuc Dang",
    "SUSI.AI",
    "TeamViewer",
    "APAC",
)
PROMPTED = ProviderConfig("key", prompt=stt.glossary_prompt(TERMS), keyterms=TERMS)


async def _chunk(answers, prompted: str, plain: str, language: str = "en") -> str:
    answers.update(prompted=prompted, plain=plain)
    text = await stt.OpenAIProvider().process_chunk(THREE_SECONDS_OF_SPEECH, language, "whisper-1", PROMPTED)
    assert sorted("prompt" in sent for sent in answers["sent"]) == [False, True]
    return text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("prompted", "plain", "caption"),
    [
        # Real Whisper answers to the same chunk, with and without the glossary prompt.
        (
            " Today we talk about VoxBento, MediaMTX and Jitsi.",
            " Today we talk about Vox Bento, Media RMTX and Jitsi.",
            "Today we talk about VoxBento, MediaMTX and Jitsi.",
        ),
        # The prompted text also added "Welcome to", which this chunk's audio didn't have.
        (
            " Welcome to Eventyay. Today we talk about VoxBento.",
            " event IA. Today we talk about Vox Bento.",
            "Eventyay. Today we talk about VoxBento.",
        ),
        (
            " Please welcome Hong Phuc Dang, I'm",
            " Please welcome Hong Phuc Dong and",
            "Please welcome Hong Phuc Dang and",
        ),
        (" and SUSI.AI and then about", " and suci.ai and then about", "and SUSI.AI and then about"),
        # The name is right even though the prompt was copied in around it.
        (" Glossary, Jitsi, Arnav Angarkar.", " Parnavangarkar.", "Arnav Angarkar."),
        # A Latin term inside Thai text; the Thai spelling of VoxBento is too unlike it to swap.
        (
            " วันนี้เราจะพูดถึง VoxBento, MediaMTX และ Jitsi",
            "วันนี้เราจะพูดถึงวาดเบนโตMediaMTSและ Gipsy",
            "วันนี้เราจะพูดถึงวาดเบนโตMediaMTXและ Gipsy",
        ),
        # The prompted text repeated the glossary; only the term that was said is kept.
        (
            " And finally, this leaves TeamViewer, APAC, EMEA, EBITDA, SMB, NRR, SMB, NRR,",
            " And finally, this leaves team viewers.",
            "And finally, this leaves TeamViewer.",
        ),
    ],
    ids=["english", "cut sentence", "part of a name", "dotted name", "copied prompt", "thai", "repeated glossary"],
)
async def test_only_the_glossary_spellings_are_taken_from_the_prompted_text(answers, prompted, plain, caption):
    assert await _chunk(answers, prompted, plain) == caption


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("prompted", "plain"),
    [
        # The prompt swallowed the words that repeat it.
        (" The", " about Vox Bento, Media RMTX and Jitsi."),
        # It wrote words from the glossary in place of what was said.
        (" Our speakers are", " Media are MTX and Jitsi. Ava speak."),
        # It copied the prompt in where other words were said.
        (" Glossary, VoxBento page on their phones.", " to page on their phones"),
        # It finished a sentence the chunk cut off (a real earnings call).
        (
            " I think now, with the leverage of 1.3 million, we're going to be able to do that.",
            " and I think now with the leverage of 1.3%",
        ),
        # The plain words are too unlike the term to be sure they stand for it.
        (" Jitsi.", " Gypsy."),
        # Nothing was heard without the prompt, so nothing is added.
        (" VoxBento.", ""),
        # The plain text heard an ordinary word whole; the prompt alone can't turn it into a term.
        (" Welcome to this Eventyay.", " Welcome to this event."),
        (" Open MediaMTX now.", " Open media now."),
        # A split name can't take the real word next to it.
        (" Welcome to Eventyay.", " Welcome to event today."),
        # Part of a name is not the name.
        (" Please welcome Hong Phuc Dang.", " Please welcome Hong Kong."),
    ],
    ids=[
        "swallowed",
        "replaced",
        "copied prompt",
        "finished sentence",
        "too unlike",
        "nothing heard",
        "ordinary word",
        "shorter word",
        "word next to a split",
        "other name",
    ],
)
async def test_the_plain_text_is_used_when_the_prompt_changed_what_was_said(answers, prompted, plain):
    assert await _chunk(answers, prompted, plain) == plain.strip()


def test_a_glossary_word_keeps_the_case_both_texts_heard():
    """Real whisper-1 answers: both wrote "us", and US in the glossary must not change it."""
    plain = "You basically then open it for us and then we will."
    assert stt.with_glossary_terms(plain, plain, ["US"]) == plain
    assert stt.with_glossary_terms("Made in the US.", "Made in the us.", ["US"]) == "Made in the US."
    assert stt.with_glossary_terms("Update to iOS now.", "Update to ios now.", ["iOS"]) == "Update to iOS now."


@pytest.mark.parametrize(
    ("prompted", "plain", "terms"),
    [(" The pipes Rust.", " The pipes rust.", ["Rust"]), (" Let's Go there.", " Let's go there.", ["Go"])],
    ids=["rust", "go"],
)
def test_a_term_written_like_a_word_does_not_capitalize_the_word(prompted, plain, terms):
    assert stt.with_glossary_terms(prompted, plain, terms) == plain.strip()


@pytest.mark.parametrize(
    ("prompted", "plain", "terms"),
    [
        (" Room 101.", " Room 102.", ["101"]),
        (" Since 2026.", " Since 2025.", ["2026"]),
        (" Buy an H200.", " Buy an H100.", ["H200"]),
        (" WELCOME TO EVENTYAY.", " WELCOME TO EVENT.", ["Eventyay"]),
        (" The Red Hat sat.", " The red cat sat.", ["Red Hat"]),
        (" On the Red Hat.", " On the red mat.", ["Red Hat"]),
        (" A New York.", " A new fork.", ["New York"]),
        (" Some Big Blue.", " Some big glue.", ["Big Blue"]),
        (" ASK RED HAT.", " ASK RED CAT.", ["Red Hat"]),
    ],
    ids=["number", "year", "model number", "capitals", "red cat", "red mat", "new fork", "big glue", "capital words"],
)
def test_a_number_or_ordinary_word_is_not_taken_for_a_term_it_looks_like(prompted, plain, terms):
    assert stt.with_glossary_terms(prompted, plain, terms) == plain.strip()


@pytest.mark.parametrize(
    ("heard", "term", "caption"),
    [
        ("voxbento", "VoxBento", "VoxBento"),
        ("Vox Bento", "VoxBento", "VoxBento"),
        ("event yeah", "Eventyay", "Eventyay"),
        ("Parnavangarkar", "Arnav Angarkar", "Arnav Angarkar"),
        ("MediaMTS", "MediaMTX", "MediaMTX"),
        ("Hong Phuc Dong", "Hong Phuc Dang", "Hong Phuc Dang"),
        ("suci.ai", "SUSI.AI", "SUSI.AI"),
        ("us", "US", "US"),
        ("open a", "OpenAI", "OpenAI"),
        ("event", "Eventyay", "event"),
        ("EVENT", "Eventyay", "EVENT"),
        ("event today", "Eventyay", "event today"),
        ("summit", "Summit Hall", "summit"),
        ("red cat", "Red Hat", "red cat"),
        ("102", "101", "102"),
        ("rust", "Rust", "rust"),
    ],
)
def test_the_rules_for_a_swap(heard, term, caption):
    """The table in with_glossary_terms' docstring."""
    assert stt.with_glossary_terms(f"So {term} is here.", f"So {heard} is here.", [term]) == f"So {caption} is here."


HEARD_FOR = {
    "Eventyay": ["event yeah", "event yay", "event", "eventually", "eventyay", "EVENT", "event IA"],
    "VoxBento": ["Vox Bento", "vox bento", "bento", "box"],
    "MediaMTX": ["Media RMTX", "MediaMTS", "media", "Media MTX"],
    "Red Hat": ["red cat", "red hat", "redhead", "Red Cat", "red"],
    "New York": ["new fork", "New York", "new", "newyork"],
    "Hong Phuc Dang": ["Hong Phuc Dong", "Hong Kong", "hong phuc dang"],
    "TeamViewer": ["team viewers", "team", "TeamViewer"],
    "SUSI.AI": ["suci.ai", "susi ai", "AI"],
    "101": ["102", "101", "one"],
    "US": ["us", "US"],
    "C++": ["C#", "C", "C++"],
    "Rust": ["rust", "Rust", "trust"],
}
# Words that both texts heard next to the term, picked to look like the terms or parts of them.
NEIGHBOURS = (
    "the a to today yeah event Event EVENT red hat Red new york open media Hong Kong Phuc US us 2025 101 102 "
    "Rust rust team viewers Vox bento ai C"
).split()


def test_a_word_both_texts_heard_next_to_a_term_is_never_rewritten():
    """Only the words the term stands for can change, whatever the words around them are."""
    for term, heard in HEARD_FOR.items():
        for said, left, right in itertools.product(heard, NEIGHBOURS, NEIGHBOURS):
            prompted, plain = f"So {left} {term} {right} here.", f"So {left} {said} {right} here."
            # A neighbour can finish the term ("red" then "hat"), and then those words are the term.
            finished = f"{said} {right}".casefold() == term.casefold()
            allowed = {plain, prompted, plain.replace(f"{said} {right}", term) if finished else plain}
            assert stt.with_glossary_terms(prompted, plain, [term]) in allowed, (term, plain)


def test_two_terms_for_the_same_words_swap_once():
    assert stt.with_glossary_terms("VoxBento VoxBento", "Vox Bento", TERMS) == "VoxBento"


@pytest.mark.parametrize(
    ("prompted", "plain", "terms", "caption"),
    [
        ("欢迎来到北京大学。", "欢迎来到北京大雪。", ["北京大学"], "欢迎来到北京大学。"),
        ("東京で北京大学に行く", "東京で北京大雪に行く", ["北京大学"], "東京で北京大学に行く"),
        ("北京大学和清华大学", "北京大雪和青华大学", ["北京大学", "清华大学"], "北京大学和清华大学"),
        ("ยินดีต้อนรับสู่วอกซ์เบนโตะ", "ยินดีต้อนรับสู่ว็อกซ์เบนโต", ["วอกซ์เบนโตะ"], "ยินดีต้อนรับสู่วอกซ์เบนโตะ"),
    ],
    ids=["chinese", "japanese", "two terms", "thai"],
)
def test_a_term_is_found_inside_text_without_spaces(prompted, plain, terms, caption):
    assert stt.with_glossary_terms(prompted, plain, terms) == caption


@pytest.mark.parametrize(
    ("prompted", "plain", "terms", "caption"),
    [
        ("Use C++.", "Use C.", ["C++"], "Use C++."),
        ("Use C++.", "Use C++.", ["C++"], "Use C++."),
        ("Use C#.", "Use C.", ["C++", "C#"], "Use C#."),
        ("Try .NET now", "Try net now", [".NET"], "Try .NET now"),
        ("Use C++.", "Use C.", ["C", "C++"], "Use C++."),
        ("Use C++.", "Use C#.", ["C++"], "Use C++."),
        ("Use C++!", "Use C+!", ["C++"], "Use C++!"),
        ("Use C++.", "Use C#.", ["C++", "C#"], "Use C#."),
        ("Use C.", "Use C++.", ["C", "C++"], "Use C++."),
        ("Rated A++.", "Rated A.", ["A+", "A++"], "Rated A++."),
        ("Use C++-based tools.", "Use C++-based tools.", ["C++"], "Use C++-based tools."),
        ("Use C++/Java.", "Use C/Java.", ["C++"], "Use C++/Java."),
    ],
    ids=[
        "trailing",
        "already right",
        "same letters",
        "leading",
        "listed after a plain term",
        "other symbols replaced",
        "part of the symbols heard",
        "plain has another term",
        "plain has the longer term",
        "longest term first",
        "separator after the term",
        "separator after a misheard term",
    ],
)
def test_a_term_keeps_its_symbols(prompted, plain, terms, caption):
    assert stt.with_glossary_terms(prompted, plain, terms) == caption


@pytest.mark.parametrize(
    ("prompted", "plain", "caption"),
    [
        ("we use voxbento", "we use Vox Bento", "we use VoxBento"),
        ("we use voxbento", "we use VoxBento", "we use VoxBento"),
    ],
    ids=["misheard", "already right"],
)
def test_the_glossary_spelling_is_used(prompted, plain, caption):
    assert stt.with_glossary_terms(prompted, plain, ["VoxBento"]) == caption


def test_a_term_without_its_symbols_in_the_prompted_text_is_not_swapped_in():
    assert stt.with_glossary_terms("Use C.", "Use C.", ["C++", "C#"]) == "Use C."


def test_without_terms_the_plain_text_is_used():
    assert stt.with_glossary_terms("VoxBento", "Vox Bento", ()) == "Vox Bento"


@pytest.fixture
def one_fails():
    """Answer one kind of request with HTTP 500 and the other with a caption."""
    state = {"failing": "prompted"}

    def answer(request: httpx.Request) -> httpx.Response:
        prompted = "prompt" in _fields(request)
        if (state["failing"] == "prompted") == prompted or state["failing"] == "both":
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json={"text": "Glossary caption." if prompted else "Plain caption."})

    pg.shared_http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    yield state
    pg.shared_http_client = None


@pytest.mark.anyio
async def test_a_failed_prompted_request_leaves_the_plain_caption(one_fails):
    one_fails["failing"] = "prompted"
    assert await stt.OpenAIProvider().process_chunk(THREE_SECONDS_OF_SPEECH, "en", "whisper-1", PROMPTED) == (
        "Plain caption."
    )


@pytest.mark.anyio
async def test_a_failed_plain_request_fails_the_chunk(one_fails):
    # The prompted text alone is never the caption: it can hold words nobody said.
    one_fails["failing"] = "plain"
    with pytest.raises(httpx.HTTPStatusError):
        await stt.OpenAIProvider().process_chunk(THREE_SECONDS_OF_SPEECH, "en", "whisper-1", PROMPTED)


@pytest.mark.anyio
async def test_when_both_requests_fail_the_error_is_raised(one_fails):
    one_fails["failing"] = "both"
    with pytest.raises(httpx.HTTPStatusError):
        await stt.OpenAIProvider().process_chunk(THREE_SECONDS_OF_SPEECH, "en", "whisper-1", PROMPTED)


@pytest.mark.anyio
async def test_cancelling_the_chunk_cancels_both_requests(monkeypatch):
    started = asyncio.Event()
    cancelled: list[bool] = []

    async def hang(self, api_key, files, data):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(stt.OpenAIProvider, "_transcribe", hang)
    task = asyncio.create_task(stt.OpenAIProvider().process_chunk(THREE_SECONDS_OF_SPEECH, "en", "whisper-1", PROMPTED))
    await started.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled == [True, True]


@pytest.mark.anyio
async def test_a_late_prompted_answer_is_not_waited_for(monkeypatch):
    stopped: list[bool] = []

    async def answer(self, api_key, files, data):
        if "prompt" not in data:
            return "Plain caption."
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            stopped.append(True)
            raise

    monkeypatch.setattr(stt.OpenAIProvider, "_transcribe", answer)
    monkeypatch.setattr(stt, "PROMPTED_GRACE_SECONDS", 0.01)
    text = await asyncio.wait_for(
        stt.OpenAIProvider().process_chunk(THREE_SECONDS_OF_SPEECH, "en", "whisper-1", PROMPTED), 1
    )
    # The chunk doesn't hold up the ones behind it, and the late request is stopped.
    assert text == "Plain caption."
    assert stopped == [True]


def _room_terms(monkeypatch, terms: list[str]) -> list[int | None]:
    looked_up: list[int | None] = []

    async def load(room_id, **limits):
        looked_up.append(room_id)
        assert limits["budget"] == stt.PROMPT_TERM_BUDGET
        return terms

    monkeypatch.setattr(stt, "load_glossary_terms", load)
    return looked_up


def _pipe(chunks: int = 2) -> AudioPipe:
    pipe = AudioPipe()
    pipe.write(SPEECH * (CHUNK // len(SPEECH)) * chunks)
    pipe.close()
    return pipe


async def _run_batch(config: ProviderConfig, room_id: int | None = 7) -> list[dict]:
    messages: list[dict] = []

    async def broadcast(_booth, message):
        messages.append(message)

    await asyncio.wait_for(
        stt.OpenAIProvider().run_stream(_pipe(), "en", "whisper-1", config, broadcast, "booth", room_id), 5
    )
    return messages


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_every_chunk_carries_the_room_glossary(monkeypatch, requests):
    looked_up = _room_terms(monkeypatch, ["Eventyay", "VoxBento"])
    await _run_batch(ProviderConfig("key"))
    # Looked up once for the stream, sent with every chunk (each chunk also goes once without it).
    assert looked_up == [7]
    prompts = [_fields(r).get("prompt") for r in requests]
    assert sorted(prompts, key=str) == ["Glossary: Eventyay, VoxBento."] * 2 + [None] * 2


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_the_room_glossary_spells_the_stream_captions(monkeypatch, answers):
    _room_terms(monkeypatch, ["Eventyay"])
    answers.update(prompted="Welcome to Eventyay.", plain="Welcome to Event IA.")
    messages = await _run_batch(ProviderConfig("key"))
    assert any(m.get("text") == "Welcome to Eventyay." for m in messages if isinstance(m, dict))
    assert not any("Event IA" in str(m.get("text")) for m in messages if isinstance(m, dict))


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_no_glossary_sends_the_same_requests_as_before(monkeypatch, requests):
    _room_terms(monkeypatch, [])
    await _run_batch(ProviderConfig("key"))
    assert requests and all(_fields(r) == {"model": "whisper-1", "language": "en"} for r in requests)


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_terms_given_in_the_config_are_used_without_a_room_lookup(monkeypatch, requests):
    looked_up = _room_terms(monkeypatch, ["Must not be used"])
    # The live demo passes its hints as terms and as a ready-made prompt.
    config = ProviderConfig("key", prompt="Glossary: Eventyay.", keyterms=("Eventyay", "VoxBento"))
    await _run_batch(config, room_id=None)
    assert looked_up == []
    assert {_fields(r).get("prompt") for r in requests} == {"Glossary: Eventyay, VoxBento.", None}


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("keyterms", "prompt"), [(("Eventyay", "VoxBento"), "Glossary: Eventyay, VoxBento."), ((), None)]
)
async def test_the_workers_glossary_is_used_without_a_room_lookup(monkeypatch, requests, keyterms, prompt):
    looked_up = _room_terms(monkeypatch, ["Must not be used"])
    # The worker's snapshot holds the event, room and booth terms, so an empty one means no prompt.
    await _run_batch(ProviderConfig("key", vocabulary=SpeechVocabulary(keyterms=keyterms)))
    assert looked_up == []
    assert {_fields(r).get("prompt") for r in requests} == {prompt, None}


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("channel", ["floor", "de", "fr"])
async def test_worker_only_prompts_the_booth_that_owns_the_term(monkeypatch, requests, channel):
    async with get_session() as session:
        event = Event(slug="oa-glossary", display_name="OpenAI glossary")
        session.add(event)
        await session.flush()
        room = Room(event_id=event.id, display_name="Main Hall")
        session.add(room)
        await session.flush()
        room_id = room.id
        fr = DBBooth(event_id=event.id, room_id=room_id, language_code="fr", language_name="French")
        de = DBBooth(event_id=event.id, room_id=room_id, language_code="de", language_name="German")
        session.add_all([fr, de])
        await session.flush()
        session.add(
            AIVocabularyEntry(
                event_id=event.id, room_id=room_id, booth_id=fr.id, source_term="Eventyay", target_term="x"
            )
        )

    worker_session = worker.TranscriptionWorkerSession(
        "oa-glossary",
        channel,
        f"oa-glossary-{room_id}-{channel}",
        AsyncMock(),
        "openai",
        "whisper-1",
        ProviderConfig("key"),
        room_id=room_id,
    )

    @asynccontextmanager
    async def one_chunk(*args):
        yield _pipe(1)
        worker_session.stop()

    lookup = AsyncMock(wraps=stt.load_glossary_terms)
    monkeypatch.setattr(stt, "load_glossary_terms", lookup)
    monkeypatch.setattr(worker, "FfmpegProcess", one_chunk)
    monkeypatch.setattr(worker._wh_worker, "enqueue_webhook", AsyncMock())
    await asyncio.wait_for(worker_session._run_loop(), 5)

    if channel == "fr":
        assert sorted((_fields(r).get("prompt") for r in requests), key=str) == ["Glossary: Eventyay.", None]
    else:
        assert len(requests) == 1
        assert "prompt" not in _fields(requests[0])
    lookup.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_a_callers_prompt_over_the_limit_is_never_sent(monkeypatch, requests):
    # Hints too long for Whisper's 224-token prompt, built into a prompt by the caller: nothing over
    # the limit is sent, so the request goes without a prompt.
    config = ProviderConfig("key", prompt=f"Glossary: {'x' * 1000}.", keyterms=("x" * 1000,))
    await _run_batch(config, room_id=None)
    assert requests and all("prompt" not in _fields(r) for r in requests)


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_a_failed_lookup_starts_captions_without_a_prompt(monkeypatch, requests, caplog):
    async def broken(*_):
        raise OperationalError("select", {}, Exception("database is locked"))

    monkeypatch.setattr(base, "_read_glossary_terms", broken)
    messages = await _run_batch(ProviderConfig("key"))
    # The lookup really ran and failed, and the captions still went out.
    assert "Could not load glossary terms for room 7" in caplog.text
    assert requests and all("prompt" not in _fields(r) for r in requests)
    assert any(m.get("text") == "Welcome to Eventyay." for m in messages if isinstance(m, dict))


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_the_room_glossary_switch_turns_the_prompt_off():
    async with get_session() as session:
        event = Event(slug="oa-glossary", display_name="OpenAI glossary")
        session.add(event)
        await session.flush()
        room = Room(event_id=event.id, display_name="Main Hall")
        session.add(room)
        await session.flush()
        session.add(
            AIVocabularyEntry(
                event_id=event.id, room_id=room.id, source_term="Eventyay", target_language="all", target_term="x"
            )
        )
        room_id = room.id

    assert await stt.load_prompt_terms(ProviderConfig("key"), room_id) == ["Eventyay"]

    async with get_session() as session:
        (await session.get(Room, room_id)).floor_ai_vocabulary_enabled = False
    assert await stt.load_prompt_terms(ProviderConfig("key"), room_id) == []


# ── Realtime path ────────────────────────────────────────────────────────


class _Socket:
    def __init__(self):
        self.sent: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Future()


async def _session_transcription(monkeypatch, config: ProviderConfig) -> dict:
    socket = _Socket()
    monkeypatch.setattr(websockets, "connect", lambda *args, **kwargs: socket)
    monkeypatch.setattr(stt, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.01)

    async def broadcast(*_):
        pass

    await asyncio.wait_for(
        stt.OpenAIProvider().run_stream(_pipe(1), "en", "gpt-live-transcribe", config, broadcast, "booth", 7), 5
    )
    return socket.sent[0]["session"]["audio"]["input"]["transcription"]


@pytest.mark.anyio
async def test_the_realtime_session_is_unchanged_with_a_glossary(monkeypatch):
    # The realtime connection gets the glossary in #1416.
    looked_up = _room_terms(monkeypatch, ["Eventyay", "VoxBento"])
    transcription = await _session_transcription(monkeypatch, ProviderConfig("key"))
    assert transcription == {"model": "gpt-live-transcribe", "languages": ["en"]}
    assert looked_up == []
