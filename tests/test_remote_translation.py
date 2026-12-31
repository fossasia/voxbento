"""The built-in models in the translator service instead of the portal process (#1205)."""

from __future__ import annotations

import asyncio
import gc
import inspect
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pycountry
import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select

import portal.globals as pg
from portal import live_demo
from portal.config import Settings, settings
from portal.database import configure, dispose, get_session, init_db
from portal.models import (
    AIVocabularyEntry,
    Event,
    Room,
    RoomTranslationLanguage,
    TranscriptSegment,
    TranscriptTranslation,
)
from portal.translations import worker as worker_module
from portal.translations.engine import Language, TranslationContext, TranslationEngineError
from portal.translations.prompts import MAX_DESCRIPTION_CHARS, MAX_TERM_CHARS
from portal.translations.providers import local
from portal.translations.providers.local import LocalProvider
from portal.translations.providers.remote import (
    MAX_GLOSSARY_ENTRIES,
    MAX_TARGETS,
    MAX_TEXT_CHARS,
    MAX_TEXTS,
    RemoteTranslationEngine,
    check_service,
    local_engine,
)
from portal.translations.service import app as service_app
from portal.translations.vocabulary import VocabularyEntryInput, resolve_vocabulary_entries
from portal.translations.worker import TranslationWorker

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "http://translator:8091"
NLLB = "nllb-200-distilled-600M"
EN = Language("en", "English")
TARGETS = [Language("fr", "French"), Language("de", "German")]
SECRET_TEXT = "private transcript words"
SECRET_TERM = "private glossary term"


class Tokenizer:
    def encode(self, text):
        return ["eng_Latn", *text.split()]

    def convert_ids_to_tokens(self, ids):
        return list(ids)

    def convert_tokens_to_ids(self, tokens):
        return list(tokens)

    def decode(self, ids, **kwargs):
        return " ".join(ids)


class Translator:
    """Answers each text with its target language's token in front, so a mixed-up column shows."""

    def __init__(self):
        self.calls = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def translate_batch(self, sources, *, target_prefix, **options):
        self.calls += 1
        self.started.set()
        self.release.wait(5)
        return [
            SimpleNamespace(hypotheses=[[*prefix, f"<{prefix[0]}>", *source[1:]]])
            for source, prefix in zip(sources, target_prefix, strict=True)
        ]


@pytest.fixture
def model(monkeypatch):
    translator = Translator()
    monkeypatch.setattr(local, "get_model_and_tokenizer", lambda name: (translator, Tokenizer()))
    monkeypatch.setattr(settings, "local_translation_models", NLLB)
    yield translator
    translator.release.set()


def use_transport(monkeypatch, transport: httpx.AsyncBaseTransport) -> list[httpx.Request]:
    """Send the portal's outbound requests to ``transport`` and record them."""
    requests: list[httpx.Request] = []

    async def record(request: httpx.Request) -> None:
        requests.append(request)

    monkeypatch.setattr(settings, "translator_base_url", BASE_URL)
    monkeypatch.setattr(
        pg, "shared_http_client", httpx.AsyncClient(transport=transport, event_hooks={"request": [record]})
    )
    return requests


@pytest.fixture
def service(monkeypatch):
    """The real service app, called in memory."""
    return use_transport(monkeypatch, httpx.ASGITransport(app=service_app))


async def remote_batch(texts=("Hello",), targets=TARGETS, context=None, model=NLLB):
    return await RemoteTranslationEngine().translate_batch(
        EN, targets, list(texts), context or TranslationContext(), model=model
    )


# ── Choosing the backend ─────────────────────────────────────────────────────


def test_the_models_run_in_the_portal_unless_a_translator_is_set(monkeypatch):
    assert Settings(_env_file=None).translator_base_url == ""
    monkeypatch.setattr(settings, "translator_base_url", "")
    assert isinstance(local_engine(), LocalProvider)
    monkeypatch.setattr(settings, "translator_base_url", BASE_URL)
    assert isinstance(local_engine(), RemoteTranslationEngine)


def test_both_backends_are_batched_and_limited_alike():
    assert RemoteTranslationEngine().kind is LocalProvider.kind
    assert RemoteTranslationEngine().max_concurrency == LocalProvider.max_concurrency


@pytest.mark.parametrize(
    ("url", "expected"),
    [("", ""), ("  ", ""), (f" {BASE_URL}/ ", BASE_URL), ("https://t.example/x", "https://t.example/x")],
)
def test_base_url_is_normalized(url, expected):
    assert Settings(_env_file=None, translator_base_url=url).translator_base_url == expected


@pytest.mark.parametrize(
    "url",
    [
        "translator:8091",
        "ftp://t",
        "http://",
        "http://t:0",
        "http://t:99999",
        "http://u:p@t",
        "http://t?x=1",
        "http://t#",
        "http://bad host:8091",
        "http://translator:8091/translate",
        "http://translator:8091/translate/",
    ],
)
def test_unsafe_base_urls_are_rejected(url):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, translator_base_url=url)


# ── The worker's flow with both backends ─────────────────────────────────────


@pytest.fixture
async def setup_db():
    configure("sqlite+aiosqlite:///:memory:")
    await init_db()
    yield
    await dispose()


@pytest.fixture(params=["in-process", "remote"])
def backend(request, monkeypatch, model):
    """The worker's built-in engine, in each of the two places it can run."""
    if request.param == "remote":
        request.getfixturevalue("service")
    else:
        monkeypatch.setattr(settings, "translator_base_url", "")
    monkeypatch.setitem(worker_module.ENGINES, "local", local_engine())
    monkeypatch.setattr(worker_module, "SCHEDULERS", {})
    return request.param


async def floor_segment(text: str) -> tuple[int, int]:
    async with get_session() as s:
        event = Event(slug="remote", display_name="Remote")
        s.add(event)
        await s.flush()
        room = Room(
            event_id=event.id,
            display_name="Hall",
            floor_language_code="en",
            floor_translation_enabled=True,
            floor_translation_provider="local",
            floor_translation_model=NLLB,
            floor_ai_vocabulary_enabled=True,
        )
        s.add(room)
        await s.flush()
        for target in TARGETS:
            s.add(
                RoomTranslationLanguage(
                    room_id=room.id, language_code=target.code, language_name=target.name, enabled=True
                )
            )
        s.add(AIVocabularyEntry(event_id=event.id, source_term="booth", target_language="fr", target_term="cabine"))
        segment = TranscriptSegment(room_id=room.id, text=text, language_code="en")
        s.add(segment)
        await s.flush()
        return room.id, segment.id


async def run_worker(text: str) -> tuple[dict[str, str], list[tuple[str, str, str | None]]]:
    """Translate one floor segment; returns what was saved and the text bundles listeners got."""
    room_id, segment_id = await floor_segment(text)
    with (
        patch("portal.tts.worker.synthesize", new=AsyncMock(return_value=b"")),
        patch("portal.websockets.manager.tts_manager.has_listeners", return_value=True),
        patch("portal.websockets.manager.TTSConnectionManager.broadcast_bundle", new_callable=AsyncMock) as sent,
    ):
        await TranslationWorker(AsyncMock()).handle_translation(room_id, segment_id, text, "remote-1-floor", "uuid", 1)
    async with get_session() as s:
        saved = (await s.scalars(select(TranscriptTranslation))).all()
    bundles = [(c.args[1], c.args[7], c.args[8]) for c in sent.await_args_list]
    return {row.language_code: row.text for row in saved}, bundles


@pytest.mark.anyio
async def test_a_segment_is_translated_saved_and_delivered_the_same_way(setup_db, backend, model):
    saved, bundles = await run_worker("The booth is open")
    assert saved == {"fr": "<fra_Latn> The cabine is open", "de": "<deu_Latn> The booth is open"}
    assert {("fr", saved["fr"], None), ("de", saved["de"], None)} <= set(bundles)
    assert model.calls == 1
    assert worker_module.scheduler_for("local", NLLB).idle()


@pytest.mark.anyio
async def test_a_model_that_fails_fails_the_segment_the_same_way(setup_db, backend, monkeypatch):
    def broken(name):
        raise RuntimeError("no model")

    monkeypatch.setattr(local, "get_model_and_tokenizer", broken)
    saved, bundles = await run_worker("Hello")
    assert saved == {}
    assert sorted(bundles) == [("de", "", "pipeline_failed"), ("fr", "", "pipeline_failed")]


@pytest.mark.anyio
async def test_a_stopped_service_fails_the_segment_and_frees_the_engine(setup_db, model, monkeypatch, caplog):
    def refuse(request):
        raise httpx.ConnectError("refused")

    use_transport(monkeypatch, httpx.MockTransport(refuse))
    monkeypatch.setitem(worker_module.ENGINES, "local", local_engine())
    monkeypatch.setattr(worker_module, "SCHEDULERS", {})
    saved, bundles = await run_worker(SECRET_TEXT)
    assert saved == {}
    assert sorted(bundles) == [("de", "", "pipeline_failed"), ("fr", "", "pipeline_failed")]
    assert model.calls == 0  # The portal never falls back to running the model itself.
    assert worker_module.scheduler_for("local", NLLB).idle()
    assert SECRET_TEXT not in caplog.text


@pytest.mark.anyio
async def test_the_slot_is_held_until_the_service_answers_a_call_that_timed_out(setup_db, backend, model, monkeypatch):
    monkeypatch.setattr(worker_module, "_inference_timeout", lambda *args: 0.05)
    model.release.clear()
    saved, bundles = await run_worker("Hello")
    assert saved == {} and {error for _, _, error in bundles} == {"pipeline_failed"}
    scheduler = worker_module.scheduler_for("local", NLLB)
    assert model.started.is_set()
    assert scheduler.running == 1
    model.release.set()
    for _ in range(200):
        if scheduler.idle():
            break
        await asyncio.sleep(0.01)
    assert scheduler.running == 0 and scheduler.idle()


@pytest.mark.anyio
async def test_a_cancelled_call_ends_only_when_the_service_has_answered(monkeypatch):
    """Cancelling a real HTTP request drops the connection while the service keeps working, unlike the
    in-memory service above, which is cancelled with it."""
    started, answer = asyncio.Event(), asyncio.Event()
    dropped = False

    async def slow_service(request):
        nonlocal dropped
        started.set()
        try:
            await answer.wait()
        except asyncio.CancelledError:
            dropped = True
            raise
        return httpx.Response(200, json={"rows": [["Bonjour", "Hallo"]]})

    use_transport(monkeypatch, httpx.MockTransport(slow_service))
    call = asyncio.create_task(remote_batch())
    await asyncio.wait_for(started.wait(), 2)
    call.cancel()
    await asyncio.sleep(0.05)
    assert not call.done() and not dropped
    answer.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(call, 2)
    assert not dropped


@pytest.mark.anyio
async def test_a_cancelled_call_whose_request_then_fails_leaves_no_unhandled_error(monkeypatch):
    started, answer = asyncio.Event(), asyncio.Event()
    unhandled: list[dict] = []

    async def failing_service(request):
        started.set()
        await answer.wait()
        raise httpx.ReadError("connection lost")

    use_transport(monkeypatch, httpx.MockTransport(failing_service))
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: unhandled.append(context))
    call = asyncio.create_task(remote_batch())
    await asyncio.wait_for(started.wait(), 2)
    call.cancel()
    await asyncio.sleep(0.05)
    answer.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(call, 2)
    del call
    gc.collect()  # A task reports an exception nobody read when it is collected.
    await asyncio.sleep(0)
    assert unhandled == []


# ── What is sent and what is accepted ────────────────────────────────────────


@pytest.mark.anyio
async def test_the_request_carries_languages_glossary_and_order(model, service):
    context = TranslationContext(
        persona="Formal",
        style="Short",
        vocabulary={"fr": [VocabularyEntryInput("booth", "all", "cabine", "A room", True, "exact", 95)]},
    )
    rows = await remote_batch(["The booth", " "], context=context)
    assert rows == [["<fra_Latn> The cabine", "<deu_Latn> The booth"], ["", ""]]
    (request,) = service
    assert str(request.url) == f"{BASE_URL}/translate"
    assert json.loads(request.content) == {
        "model": NLLB,
        "source": {"code": "en", "name": "English"},
        "targets": [{"code": "fr", "name": "French"}, {"code": "de", "name": "German"}],
        "texts": ["The booth", " "],
        "persona": "Formal",
        "style": "Short",
        "vocabulary": {
            "fr": [
                {
                    "source_term": "booth",
                    "target_language": "all",
                    "target_term": "cabine",
                    "description": "A room",
                    "case_sensitive": True,
                    "match_type": "exact",
                    "priority": 95,
                }
            ]
        },
    }


@pytest.mark.anyio
async def test_a_failed_cell_keeps_its_column(model, service):
    targets = [TARGETS[0], Language("xx", "Unknown"), TARGETS[1]]
    assert await remote_batch(targets=targets) == [["<fra_Latn> Hello", None, "<deu_Latn> Hello"]]


@pytest.mark.anyio
async def test_a_single_text_goes_through_the_service_too(model, service):
    text = await RemoteTranslationEngine().translate_text(EN, TARGETS[0], "Hello", TranslationContext(), model=NLLB)
    assert text == "<fra_Latn> Hello"
    assert len(service) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, text=SECRET_TEXT),
        httpx.Response(200, text=SECRET_TEXT),
        httpx.Response(200, json=[[SECRET_TEXT, SECRET_TEXT]]),
        httpx.Response(200, json={"rows": [[SECRET_TEXT, {"text": SECRET_TEXT}]]}),
        httpx.Response(200, json={"rows": [[SECRET_TEXT]]}),
        httpx.Response(200, json={"rows": []}),
        httpx.Response(302, headers={"Location": "http://elsewhere/"}),
    ],
)
async def test_a_bad_reply_raises_without_quoting_it(monkeypatch, answer):
    use_transport(monkeypatch, httpx.MockTransport(lambda request: answer))
    with pytest.raises(TranslationEngineError) as error:
        await remote_batch([SECRET_TEXT])
    assert SECRET_TEXT not in repr(error.value) and SECRET_TEXT not in repr(error.value.__cause__)


@pytest.mark.anyio
async def test_a_value_that_cannot_be_sent_is_not_quoted_in_the_error(service):
    entry = SimpleNamespace(
        source_term=SECRET_TERM,
        target_language="fr",
        target_term=SECRET_TERM,
        description=None,
        case_sensitive=False,
        match_type="phrase",
        priority=0,
    )
    with pytest.raises(ValidationError) as error:
        await remote_batch([{"text": SECRET_TEXT}], context=TranslationContext(vocabulary={"fr": [entry]}))
    assert SECRET_TEXT not in str(error.value) and SECRET_TERM not in str(error.value)
    assert service == []


@pytest.mark.anyio
async def test_the_service_rejects_a_malformed_request_without_echoing_it(model, service):
    body = {"model": NLLB, "source": {"code": "en", "name": "English"}, "targets": "fr", "texts": [SECRET_TEXT]}
    response = await pg.get_http_client().post(f"{BASE_URL}/translate", json=body)
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid translation request"}
    assert model.calls == 0


@pytest.mark.anyio
async def test_the_largest_calls_the_portal_makes_are_accepted(service, monkeypatch):
    """Every ISO 639-1 language, a full glossary for each, and a persona and style of any length."""

    async def answer(self, source, targets, texts, context, *, model, api_key=None):
        return [["ok"] * len(targets) for _ in texts]

    monkeypatch.setattr(LocalProvider, "translate_batch", answer)
    targets = [
        Language(language.alpha_2, language.name) for language in pycountry.languages if hasattr(language, "alpha_2")
    ]
    worker_entries = inspect.signature(resolve_vocabulary_entries).parameters["max_entries"].default
    demo_entries = live_demo.MAX_SITE_GLOSSARY + live_demo.MAX_VISITOR_GLOSSARY + live_demo.MAX_NAMES
    entry = VocabularyEntryInput("s" * MAX_TERM_CHARS, "all", "t" * MAX_TERM_CHARS, "d" * MAX_DESCRIPTION_CHARS)
    context = TranslationContext(
        persona="p" * 5000,
        style="s" * 5000,
        vocabulary={target.code: [entry] * max(worker_entries, demo_entries) for target in targets},
    )
    rows = await remote_batch(["x" * MAX_TEXT_CHARS], targets=targets, context=context, model="m" * 100)
    assert rows == [["ok"] * len(targets)]


@pytest.mark.anyio
async def test_a_text_over_the_limit_is_cut_instead_of_rejected(model, service):
    """The models read only the start of a text this long, in either process."""
    rows = await remote_batch(["Hello".ljust(MAX_TEXT_CHARS) + "tail", "Goodbye"])
    assert rows == [["<fra_Latn> Hello", "<deu_Latn> Hello"], ["<fra_Latn> Goodbye", "<deu_Latn> Goodbye"]]
    (request,) = service
    assert json.loads(request.content)["texts"] == ["Hello".ljust(MAX_TEXT_CHARS), "Goodbye"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "oversized",
    [
        {"texts": [SECRET_TEXT] * (MAX_TEXTS + 1)},
        {"texts": [SECRET_TEXT.ljust(MAX_TEXT_CHARS + 1, "x")]},
        {"targets": [{"code": "fr", "name": "French"}] * (MAX_TARGETS + 1)},
        {"targets": [{"code": "fr", "name": "x" * 1001}]},
        {"persona": "x" * 1001},
        {"style": "x" * 1001},
        {
            "vocabulary": {
                "fr": [{"source_term": "a", "target_language": "fr", "target_term": "b"}] * (MAX_GLOSSARY_ENTRIES + 1)
            }
        },
        {"vocabulary": {"fr": [{"source_term": "x" * 1001, "target_language": "fr", "target_term": "b"}]}},
        {"vocabulary": {str(code): [] for code in range(MAX_TARGETS + 1)}},
    ],
)
async def test_the_service_rejects_an_oversized_request(model, service, oversized):
    body = {
        "model": NLLB,
        "source": {"code": "en", "name": "English"},
        "targets": [{"code": "fr", "name": "French"}],
        "texts": [SECRET_TEXT],
    }
    response = await pg.get_http_client().post(f"{BASE_URL}/translate", json=body | oversized)
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid translation request"}
    assert model.calls == 0


@pytest.mark.anyio
async def test_a_service_error_is_logged_by_type_only(service, monkeypatch, caplog):
    async def fail(*args, **kwargs):
        raise KeyError(SECRET_TEXT)

    monkeypatch.setattr(LocalProvider, "translate_batch", fail)
    with pytest.raises(TranslationEngineError):
        await remote_batch([SECRET_TEXT])
    assert "KeyError" in caplog.text
    assert SECRET_TEXT not in caplog.text


@pytest.mark.anyio
async def test_texts_and_glossary_are_never_logged(model, service, caplog):
    caplog.set_level(logging.DEBUG)
    context = TranslationContext(vocabulary={"fr": [VocabularyEntryInput(SECRET_TERM, "fr", SECRET_TERM)]})
    assert await remote_batch([f"{SECRET_TEXT} {SECRET_TERM}"], context=context)
    assert SECRET_TEXT not in caplog.text and SECRET_TERM not in caplog.text


# ── The service on its own ───────────────────────────────────────────────────


def translate_body(model_name=NLLB):
    return {
        "model": model_name,
        "source": {"code": "en", "name": "English"},
        "targets": [{"code": "fr", "name": "French"}],
        "texts": ["Hello"],
    }


@pytest.mark.anyio
async def test_a_busy_model_refuses_a_second_call_until_the_dropped_one_has_finished(model, service):
    """The portal frees its slot when the connection drops, but the model is still running."""
    # The service refuses what the portal's scheduler never sends, so a valid call is not refused.
    assert RemoteTranslationEngine.max_concurrency == 1
    client = pg.get_http_client()
    model.release.clear()
    dropped = asyncio.create_task(client.post(f"{BASE_URL}/translate", json=translate_body()))
    assert await asyncio.to_thread(model.started.wait, 2)
    dropped.cancel()
    await asyncio.sleep(0.05)

    refused = await client.post(f"{BASE_URL}/translate", json=translate_body())
    assert refused.status_code == 503
    assert model.calls == 1
    # Another model is free (this one is not offered here, so its cell is empty).
    other = await client.post(f"{BASE_URL}/translate", json=translate_body("m2m100_418M"))
    assert other.status_code == 200

    model.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(dropped, 2)
    for _ in range(2):  # Free again after a cancelled call, and after one that succeeded.
        assert await remote_batch() == [["<fra_Latn> Hello", "<deu_Latn> Hello"]]


@pytest.mark.anyio
async def test_a_model_is_free_again_after_a_call_that_failed(service, monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError("model crashed")

    monkeypatch.setattr(LocalProvider, "translate_batch", fail)
    client = pg.get_http_client()
    answers = [await client.post(f"{BASE_URL}/translate", json=translate_body()) for _ in range(2)]
    assert [answer.status_code for answer in answers] == [500, 500]


@pytest.mark.anyio
async def test_the_service_check_passes_only_when_the_service_answers(monkeypatch, service):
    await check_service()
    assert [str(request.url) for request in service] == [f"{BASE_URL}/healthz"]

    use_transport(monkeypatch, httpx.MockTransport(lambda request: httpx.Response(503)))
    with pytest.raises(TranslationEngineError):
        await check_service()


def test_the_service_starts_without_the_portals_settings(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", "from portal.translations.service import app; print(app.title)"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "VoxBento translator"


def test_the_compose_override_runs_the_service_privately_on_the_portals_models():
    base = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["portal"]
    services = yaml.safe_load((ROOT / "docker-compose.translator.yml").read_text())["services"]
    translator, portal = services["translator"], services["portal"]
    assert "ports" not in translator and "env_file" not in translator
    assert translator["image"] == base["image"]
    assert "supertonic-cache:/root/.cache" in base["volumes"]
    assert translator["volumes"] == ["supertonic-cache:/root/.cache:ro"]
    # Only the portal shares a network with the service, and it keeps the one it has.
    assert translator["networks"] == ["translator"]
    assert portal.pop("networks") == ["default", "translator"]
    # A key without a value is passed on as it is, so both services get the same models.
    assert translator["environment"] == {
        "LOCAL_TRANSLATION_MODELS": None,
        "LIVE_DEMO_TRANSLATION_MODEL": None,
        "HF_HUB_OFFLINE": "1",
    }
    assert portal == {
        "environment": {
            "TRANSLATOR_BASE_URL": "http://translator:8091",
            "LOCAL_TRANSLATION_MODELS": None,
            "LIVE_DEMO_TRANSLATION_MODEL": None,
        }
    }
