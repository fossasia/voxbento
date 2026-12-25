"""The built-in Supertonic voice is loaded at startup, so the first spoken segment is not lost (#1698)."""

from __future__ import annotations

import logging

import pytest

from portal.database import configure, create_event, create_room, dispose, get_session, init_db
from portal.models import Room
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


async def _room(provider: str = "supertonic", voice: bool = True) -> None:
    async with get_session() as session:
        event = await create_event(session, slug="conf", display_name="Conf")
        room = await session.get(Room, (await create_room(session, event_id=event.id, display_name="Main")).id)
        room.floor_translation_enabled = True
        room.floor_tts_enabled = voice
        room.floor_tts_provider = provider


@pytest.mark.anyio
async def test_the_voice_is_loaded_when_a_room_speaks_with_it(db, engine):
    await _room()
    await worker.warm_up_local_voice()
    assert engine == [1]


@pytest.mark.anyio
async def test_a_model_not_yet_downloaded_is_not_fetched_on_startup(db, engine, monkeypatch):
    monkeypatch.setattr(supertonic, "model_downloaded", lambda: False)
    await _room()
    await worker.warm_up_local_voice()
    assert engine == []


@pytest.mark.anyio
@pytest.mark.parametrize(("provider", "voice"), [("deepgram", True), ("supertonic", False)])
async def test_the_voice_is_not_loaded_when_no_room_speaks_with_it(db, engine, provider, voice):
    await _room(provider, voice)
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


def test_without_the_supertonic_extra_the_model_counts_as_missing(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_supertonic(name, *args, **kwargs):
        if name.startswith("supertonic"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_supertonic)
    assert supertonic.model_downloaded() is False
