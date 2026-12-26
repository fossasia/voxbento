"""The built-in Supertonic voice is loaded at startup, so the first spoken segment is not lost (#1698)."""

from __future__ import annotations

import builtins
import logging
import sys
import types
from datetime import UTC, datetime

import pytest

from portal.database import configure, create_event, create_room, dispose, get_session, init_db
from portal.models import Event, Room, RoomTranslationLanguage
from portal.tts import worker
from portal.tts.providers import supertonic
from portal.tts.providers.supertonic import SupertonicTTSProvider


@pytest.fixture
async def db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
def engine(monkeypatch):
    """A stand-in for building the engine: counts the builds, the model starts on disk, nothing loaded."""
    builds = []
    monkeypatch.setattr(SupertonicTTSProvider, "_tts", None)
    monkeypatch.setattr(SupertonicTTSProvider, "_get_engine", classmethod(lambda cls: builds.append(1)))
    monkeypatch.setattr(supertonic, "model_downloaded", lambda: True)
    return builds


async def _room(provider: str = "supertonic", voice: bool = True, spoken: bool = True, deleted: bool = False) -> None:
    async with get_session() as session:
        event = await create_event(session, slug="conf", display_name="Conf")
        room = await session.get(Room, (await create_room(session, event_id=event.id, display_name="Main")).id)
        room.floor_translation_enabled = True
        room.floor_tts_enabled = voice
        room.floor_tts_provider = provider
        # ``spoken=False`` is a language set to AI text: translated for reading, never spoken.
        session.add(
            RoomTranslationLanguage(
                room_id=room.id, language_code="fr", language_name="French", enabled=True, tts_enabled=spoken
            )
        )
        if deleted:
            (await session.get(Event, event.id)).deleted_at = datetime.now(UTC)


@pytest.mark.anyio
async def test_the_voice_is_loaded_when_a_room_speaks_with_it(db, engine):
    await _room()
    await worker.warm_up_local_voice()
    assert engine == [1]


@pytest.mark.anyio
async def test_a_model_not_yet_downloaded_is_not_fetched_on_startup(db, engine, monkeypatch):
    downloads = []
    monkeypatch.setattr(supertonic, "model_downloaded", lambda: False)
    monkeypatch.setattr(supertonic, "trigger_supertonic_download", lambda: downloads.append(1))
    await _room()
    await worker.warm_up_local_voice()
    assert (engine, downloads) == ([], [])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "room",
    [
        {"provider": "deepgram"},
        {"voice": False},
        {"spoken": False},
        {"deleted": True},
    ],
    ids=["other provider", "voice off", "AI text only", "deleted event"],
)
async def test_the_voice_is_not_loaded_when_no_room_speaks_with_it(db, engine, room):
    await _room(**room)
    await worker.warm_up_local_voice()
    assert engine == []


@pytest.mark.anyio
async def test_a_loaded_voice_is_not_built_again(db, engine, monkeypatch):
    monkeypatch.setattr(SupertonicTTSProvider, "_tts", object())
    await _room()
    await worker.warm_up_local_voice()
    assert engine == []


@pytest.mark.anyio
async def test_a_failed_warm_up_only_logs(db, engine, monkeypatch, caplog):
    def broken(cls):
        raise RuntimeError("model files are damaged")

    monkeypatch.setattr(SupertonicTTSProvider, "_get_engine", classmethod(broken))
    await _room()
    with caplog.at_level(logging.WARNING, logger="portal.tts.worker"):
        await worker.warm_up_local_voice()
    assert "Supertonic warm-up failed" in caplog.text


@pytest.mark.parametrize("present", [True, False])
def test_the_model_counts_as_downloaded_when_its_files_are_on_disk(monkeypatch, present):
    asked = []
    loader = types.ModuleType("supertonic.loader")
    loader.get_cache_dir = lambda: "/cache/supertonic3"
    loader.has_all_onnx_modules = lambda model_dir: asked.append(model_dir) or present
    monkeypatch.setitem(sys.modules, "supertonic", types.ModuleType("supertonic"))
    monkeypatch.setitem(sys.modules, "supertonic.loader", loader)
    assert supertonic.model_downloaded() is present
    assert asked == ["/cache/supertonic3"]


def test_without_the_supertonic_extra_the_model_counts_as_missing(monkeypatch):
    real_import = builtins.__import__

    def no_supertonic(name, *args, **kwargs):
        if name.startswith("supertonic"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_supertonic)
    assert supertonic.model_downloaded() is False
