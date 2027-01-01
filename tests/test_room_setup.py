"""Guided room setup: one form for a room's language, how each listener language is delivered, and captions."""

from __future__ import annotations

import asyncio
import json
import re
from html.parser import HTMLParser

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from starlette.datastructures import FormData

from fastapi_app import app
from portal import program_ingest, room_setup
from portal.auth import create_user_token
from portal.config import settings
from portal.crypto import encrypt_val
from portal.database import (
    configure,
    create_booth,
    create_event,
    create_invite_token,
    create_room,
    dispose,
    get_session,
    init_db,
    list_booths_for_room,
    set_event_membership,
    set_room_membership,
)
from portal.meeting_source import validate_meeting_url
from portal.models import Event, InviteToken, Room, RoomTranslationLanguage, User
from portal.roles import EVENT_OWNER, ROOM_COORDINATOR
from portal.room_setup import (
    AI_TEXT,
    AI_VOICE,
    BOTH,
    INTERPRETER,
    engine_catalog,
    parse_plan,
)
from portal.routers import admin
from portal.transcription.constants import ALLOWED_MODELS, ProviderEnum
from portal.transcription.vocabulary import load_vocabulary_terms

# These tests are not about CSRF; their requests carry the token a real page would send.
pytestmark = pytest.mark.usefixtures("auto_csrf")

ORIGIN = {"origin": "http://test"}


@pytest.fixture(autouse=True)
def installed_optional_engines(monkeypatch):
    monkeypatch.setattr(room_setup, "find_spec", lambda name: object())
    monkeypatch.setattr(settings, "nvidia_function_id", "test-function")


@pytest.fixture
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def admin_cookie(setup_db):
    async with get_session() as s:
        admin = User(email="setup-admin@example.com", display_name="Admin", is_admin=True, email_verified=True)
        s.add(admin)
        await s.flush()
        admin_id = admin.id
    return {"user_token": create_user_token(user_id=admin_id, email="setup-admin@example.com", is_admin=True)}


@pytest.fixture
async def event_room(setup_db):
    async with get_session() as s:
        event = await create_event(s, slug="setupcon", display_name="SetupCon")
        room = await create_room(s, event_id=event.id, display_name="Main Hall")
        await create_booth(s, event_id=event.id, room_id=room.id, language_code="fr", language_name="French")
    return event, room


def _form(**fields: object) -> FormData:
    items: list[tuple[str, str]] = []
    for key, value in fields.items():
        for v in value if isinstance(value, list) else [value]:
            items.append((key, str(v)))
    return FormData(items)


def _event(**keys: object) -> Event:
    return Event(slug="x", display_name="X", transcription_api_enabled=False, **keys)


async def _room(room_id: int) -> Room:
    async with get_session() as s:
        return await s.get(Room, room_id)


async def _ai_codes(room_id: int) -> set[str]:
    async with get_session() as s:
        rows = await s.scalars(
            select(RoomTranslationLanguage.language_code).where(
                RoomTranslationLanguage.room_id == room_id, RoomTranslationLanguage.enabled.is_(True)
            )
        )
        return set(rows)


async def _voice_codes(room_id: int) -> set[str]:
    async with get_session() as s:
        rows = await s.scalars(
            select(RoomTranslationLanguage.language_code).where(
                RoomTranslationLanguage.room_id == room_id,
                RoomTranslationLanguage.enabled.is_(True),
                RoomTranslationLanguage.tts_enabled.is_(True),
            )
        )
        return set(rows)


async def _booth_codes(room_id: int) -> list[str]:
    async with get_session() as s:
        return [b.language_code for b in await list_booths_for_room(s, room_id)]


# ── Engines ────────────────────────────────────────────────────────────────


def test_without_keys_only_self_hosted_engines_are_offered():
    catalog = engine_catalog(_event())
    assert [e.provider for e in catalog.speech] == ["local"]
    assert [e.provider for e in catalog.translation] == ["local"]
    assert [e.provider for e in catalog.voice] == ["supertonic"]
    assert catalog.locked == (
        "Deepgram",
        "ElevenLabs",
        "OpenAI",
        "Atlas Cloud",
        "NVIDIA",
        "Anthropic",
        "Google Gemini",
        "Groq",
        "OpenRouter",
    )


def test_engines_with_keys_are_offered_first():
    key = encrypt_val("sk-test")
    event = _event(encrypted_deepgram_api_key=key, encrypted_translation_openai_api_key=key)
    event.transcription_api_enabled = True
    catalog = engine_catalog(event)
    assert catalog.speech[0].provider == "deepgram"
    assert catalog.translation[0].provider == "openai"
    assert catalog.voice[0].provider == "deepgram"
    # OpenAI still appears: the captions key is separate from the translation key.
    assert "Deepgram" not in catalog.locked and "OpenAI" in catalog.locked


def test_cloud_captions_need_the_event_transcription_switch():
    catalog = engine_catalog(_event(encrypted_deepgram_api_key=encrypt_val("k")))
    assert [e.provider for e in catalog.speech] == ["local"]
    # The voice reads the same key directly, so it is available.
    assert catalog.voice[0].provider == "deepgram"


def test_missing_optional_dependencies_are_not_offered(monkeypatch):
    monkeypatch.setattr(room_setup, "find_spec", lambda name: None)
    event = _event(encrypted_nvidia_api_key=encrypt_val("k"))
    event.transcription_api_enabled = True
    catalog = engine_catalog(event)
    assert "nvidia" not in {engine.provider for engine in catalog.speech}
    assert catalog.voice == ()
    assert not room_setup.blank_plan(catalog).ai_voice
    assert any("supertonic extra" in reason for reason in catalog.unavailable)


def test_nvidia_requires_its_function_id(monkeypatch):
    monkeypatch.setattr(settings, "nvidia_function_id", "")
    event = _event(encrypted_nvidia_api_key=encrypt_val("k"))
    event.transcription_api_enabled = True
    assert "nvidia" not in {engine.provider for engine in engine_catalog(event).speech}


def test_locked_services_are_listed_for_each_kind():
    event = _event(encrypted_deepgram_api_key=encrypt_val("k"))
    event.transcription_api_enabled = True
    catalog = engine_catalog(event)
    assert "Deepgram" not in catalog.locked_speech
    assert "ElevenLabs" in catalog.locked_speech
    assert "Anthropic" in catalog.locked_translation
    assert "Anthropic" not in catalog.locked_speech
    assert "ElevenLabs" not in catalog.locked_translation
    assert set(catalog.locked_speech + catalog.locked_translation) <= set(catalog.locked)


def test_booth_speech_models_are_all_accepted_by_a_booth():
    models = room_setup.booth_speech_models()
    for provider, options in models.items():
        accepted = ALLOWED_MODELS[ProviderEnum(provider)]
        assert options, provider
        assert all(value in accepted for value, _ in options), provider
    # Rooms and booths both offer every built-in Whisper size.
    sizes = ["tiny", "base", "small", "medium", "large-v2", "large-v3"]
    assert [value for value, _ in models["local"]] == sizes
    assert [value for value, _ in room_setup.SPEECH_MODELS["local"]] == sizes


# ── Reading the form ───────────────────────────────────────────────────────


def _parse(**fields: object):
    base: dict[str, object] = {
        "display_name": "Main Hall",
        "spoken_language": "en",
        "speech_engine": "local",
        "translation_engine": "local",
        "voice_engine": "supertonic",
    }
    base.update(fields)
    return parse_plan(_form(**base), engine_catalog(_event()))


def test_each_language_is_delivered_one_way():
    plan, errors = _parse(
        languages=["es", "fr", "de"], delivery_es=INTERPRETER, delivery_fr=AI_VOICE, delivery_de=AI_TEXT
    )
    assert not errors
    assert plan.languages == (("es", INTERPRETER), ("fr", AI_VOICE), ("de", AI_TEXT))
    assert plan.interpreter_languages == ("es",)
    assert plan.ai_languages == ("fr", "de")
    assert plan.voice_languages == ("fr",)


@pytest.mark.parametrize("delivery", ["", BOTH, "ai"])
def test_a_language_needs_exactly_one_delivery(delivery):
    plan, errors = _parse(languages=["es"], delivery_es=delivery)
    assert any("Choose Interpreter, AI voice or AI captions for Spanish." in e for e in errors), errors
    assert plan.languages == (("es", ""),)


def test_the_rooms_own_language_and_duplicates_are_dropped():
    plan, errors = _parse(languages=["en", "es", "es", ""], delivery_es=INTERPRETER)
    assert not errors
    assert plan.languages == (("es", INTERPRETER),)


@pytest.mark.parametrize("delivery", [AI_VOICE, AI_TEXT])
def test_ai_turns_captions_on(delivery):
    plan, errors = _parse(languages=["es"], delivery_es=delivery)
    assert not errors
    assert plan.captions is True


def test_captions_are_optional_for_interpreters_only():
    plan, _ = _parse(languages=["es"], delivery_es=INTERPRETER)
    assert plan.captions is False
    plan, _ = _parse(languages=["es"], delivery_es=INTERPRETER, captions="on")
    assert plan.captions is True


def test_ai_services_default_to_the_recommended_ones():
    plan, errors = parse_plan(
        _form(display_name="Main Hall", spoken_language="en", languages=["fr"], delivery_fr=AI_VOICE),
        engine_catalog(_event()),
    )
    assert not errors
    assert (plan.speech_engine, plan.translation_engine, plan.voice_engine) == ("local", "local", "supertonic")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"display_name": "", "languages": ["es"], "delivery_es": INTERPRETER}, "Give the room a name."),
        ({"languages": ["xx"]}, "isn't recognised"),
        ({}, "Choose at least one listener language, or turn on captions."),
        (
            {"languages": ["es"], "delivery_es": AI_TEXT, "translation_engine": "openai"},
            "Choose a service to translate",
        ),
        (
            {"spoken_language": "zz", "languages": ["es"], "delivery_es": INTERPRETER},
            "language spoken in the room",
        ),
    ],
)
def test_problems_are_explained(fields, message):
    _, errors = _parse(**fields)
    assert any(message in e for e in errors), errors


def test_captions_only_room_is_allowed():
    plan, errors = _parse(captions="on")
    assert not errors
    assert plan.languages == () and plan.captions


def test_unsupported_local_translation_is_explained():
    _, errors = _parse(languages=["br"], delivery_br=AI_TEXT)
    assert any("The built-in translator doesn't support Breton" in error for error in errors)


def test_local_translation_support_is_checked_by_language_code():
    """Greek was refused while support was looked up by English name, which two tables spelled differently."""
    _, errors = _parse(spoken_language="el", languages=["fr", "zh"], delivery_fr=AI_TEXT, delivery_zh=AI_TEXT)
    assert not errors

    _, errors = _parse(spoken_language="br", languages=["fr", "no"], delivery_fr=AI_TEXT, delivery_no=AI_TEXT)
    assert any("The built-in translator doesn't support Breton, Norwegian" in error for error in errors), errors


def test_unsupported_ai_voice_is_explained_per_language():
    _, errors = _parse(languages=["th", "fr"], delivery_th=AI_VOICE, delivery_fr=AI_VOICE)
    assert errors == (
        "AI voice isn't supported for Thai: Supertonic (built in) can't speak it. Choose AI captions so listeners "
        "can read it, or Interpreter, or another voice under AI services in the review step.",
    )
    _, errors = _parse(languages=["th", "fr"], delivery_th=AI_TEXT, delivery_fr=AI_VOICE)
    assert not errors


def test_ai_voice_without_any_voice_service_is_explained(monkeypatch):
    monkeypatch.setattr(room_setup, "find_spec", lambda name: None)
    form = _form(display_name="Main Hall", spoken_language="en", languages=["fr"], delivery_fr=AI_VOICE)
    _, errors = parse_plan(form, engine_catalog(_event()))
    assert any("AI voice isn't available for French: no voice service is set up" in e for e in errors), errors
    form = _form(display_name="Main Hall", spoken_language="en", languages=["fr"], delivery_fr=AI_TEXT)
    assert parse_plan(form, engine_catalog(_event()))[1] == ()


def test_voice_support_is_listed_for_the_form():
    support = engine_catalog(_event(encrypted_deepgram_api_key=encrypt_val("k"))).voice_support
    assert "fr" in support["deepgram"] and "mr" not in support["deepgram"] and "hi" not in support["deepgram"]
    assert "fr" in support["supertonic"]


def test_elevenlabs_voice_speaks_thai():
    """English talks are read aloud in Thai, which no Deepgram Aura voice speaks."""
    event = _event(encrypted_deepgram_api_key=encrypt_val("k"), encrypted_elevenlabs_api_key=encrypt_val("k"))
    catalog = engine_catalog(event)
    assert "th" in catalog.voice_support["elevenlabs"] and "th" not in catalog.voice_support["deepgram"]
    form = _form(
        display_name="Main Hall",
        spoken_language="en",
        languages=["th"],
        delivery_th=AI_VOICE,
        voice_engine="elevenlabs",
    )
    plan, errors = parse_plan(form, catalog)
    assert errors == () and plan.voice_engine == "elevenlabs"


def test_elevenlabs_voice_needs_its_key():
    catalog = engine_catalog(_event(encrypted_deepgram_api_key=encrypt_val("k")))
    assert catalog.find("voice", "elevenlabs") is None
    assert "ElevenLabs" in catalog.locked
    assert "th" in catalog.locked_voice_support["ElevenLabs"]
    assert "Deepgram" not in catalog.locked_voice_support


@pytest.mark.anyio
async def test_saving_legacy_spoken_language_booth_keeps_its_invites(admin_cookie, event_room):
    event, room = event_room
    async with get_session() as session:
        booth = await create_booth(
            session, event_id=event.id, room_id=room.id, language_code="en", language_name="English"
        )
        invite = await create_invite_token(session, booth_id=booth.id, role=INTERPRETER)
        token = invite.token
    async with _client() as client:
        response = await client.post(
            f"/admin/events/{event.id}/rooms/{room.id}/setup",
            data={
                "display_name": "Renamed",
                "spoken_language": "en",
                "languages": ["en", "fr"],
                "delivery_en": INTERPRETER,
                "delivery_fr": INTERPRETER,
            },
            headers=ORIGIN,
            cookies=admin_cookie,
        )
    assert response.status_code == 303
    assert await _booth_codes(room.id) == ["en", "fr"]
    async with get_session() as session:
        assert await session.get(InviteToken, token) is not None


@pytest.mark.anyio
async def test_captions_only_setup_can_be_saved_again(admin_cookie, event_room):
    event, room = event_room
    async with get_session() as session:
        db_room = await session.get(Room, room.id)
        db_room.floor_transcription_enabled = True
        for booth in await list_booths_for_room(session, room.id):
            await session.delete(booth)
        snapshot = await room_setup.load_snapshot(session, db_room, engine_catalog(event))
    assert snapshot.plan.languages == () and snapshot.plan.captions


@pytest.mark.anyio
async def test_workspace_setup_is_owner_only(event_room):
    event, room = event_room
    async with get_session() as session:
        owner = User(email="owner@example.com", display_name="Owner", email_verified=True)
        coordinator = User(email="coordinator@example.com", display_name="Coordinator", email_verified=True)
        session.add_all([owner, coordinator])
        await session.flush()
        await set_event_membership(session, user_id=owner.id, event_id=event.id, role=EVENT_OWNER)
        await set_room_membership(session, user_id=coordinator.id, room_id=room.id, role=ROOM_COORDINATOR)
        owner_cookie = {"user_token": create_user_token(user_id=owner.id, email=owner.email)}
        coordinator_cookie = {"user_token": create_user_token(user_id=coordinator.id, email=coordinator.email)}
    data = {"display_name": "Owner's room", "spoken_language": "en", "languages": ["es"], "delivery_es": INTERPRETER}
    async with _client() as client:
        for path in (f"/workspace/events/{event.id}/rooms/new", f"/workspace/events/{event.id}/rooms/{room.id}/setup"):
            assert (await client.get(path, cookies=coordinator_cookie)).status_code == 403
            assert (await client.post(path, cookies=coordinator_cookie, data=data, headers=ORIGIN)).status_code == 403
            assert (await client.get(path, cookies=owner_cookie)).status_code == 200
            assert (
                await client.post(
                    path, cookies=owner_cookie, data=data, headers={"origin": "https://elsewhere.example"}
                )
            ).status_code == 403
            response = await client.post(path, cookies=owner_cookie, data=data, headers=ORIGIN)
            assert response.status_code == 303
            assert response.headers["location"].startswith("/workspace/")


# ── The meeting a new room gets ──────────────────────────────────────────


@pytest.mark.parametrize(("one", "other"), [("主会场", "会议室"), ("Main Hall", "Main-Hall"), ("Hall A", "Hall-A")])
def test_rooms_of_one_event_get_meetings_of_their_own(one, other):
    """#1485: only the ASCII letters and digits of a room's name are kept, so these pairs were one meeting."""
    assert room_setup.default_jitsi_url("qa", 1, one) != room_setup.default_jitsi_url("qa", 2, other)


def test_the_default_meeting_is_named_after_the_event_what_is_left_of_the_rooms_name_and_its_id():
    base = settings.effective_jitsi_base_url.rstrip("/")
    assert room_setup.default_jitsi_url("qa", 7, "Main Hall") == f"{base}/Voxbento-qa-MainHall--7"
    assert room_setup.default_jitsi_url("qa", 8, "主会场") == f"{base}/Voxbento-qa---8"


def test_a_new_rooms_default_meeting_is_not_one_an_older_room_of_the_event_keeps():
    """Before #1485 a room named "7" was given Voxbento-<event>-7, and it keeps that link."""
    older_rooms_link = f"{settings.effective_jitsi_base_url.rstrip('/')}/Voxbento-qa-7"
    assert room_setup.default_jitsi_url("qa", 7, "主会场") != older_rooms_link


def test_a_new_rooms_default_meeting_is_not_one_an_older_room_of_another_event_keeps():
    """An event slug may hold hyphens: the room "130" of "summit-hall" keeps Voxbento-summit-hall-130."""
    older_rooms_link = f"{settings.effective_jitsi_base_url.rstrip('/')}/Voxbento-summit-hall-130"
    assert room_setup.default_jitsi_url("summit", 130, "hall") != older_rooms_link


def test_the_default_meeting_of_a_long_room_name_is_a_link_the_meeting_source_takes():
    """A room name may be 200 characters and an event slug 64; a meeting link's last part may be 200."""
    url = room_setup.default_jitsi_url("e" * 64, 123456, "Hall" * 50)
    name = url.rsplit("/", 1)[1]
    assert len(name) == 200 and name.endswith("--123456")
    assert validate_meeting_url(url) == url


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "fields"),
    [
        ("rooms/new", {"spoken_language": "en", "languages": ["es"], "delivery_es": INTERPRETER}),
        ("rooms/", {}),
        ("setup/rooms", {}),
    ],
)
async def test_two_rooms_added_with_non_latin_names_do_not_share_a_meeting(admin_cookie, event_room, path, fields):
    event, _ = event_room
    async with _client() as c:
        for name in ("主会场", "会议室"):
            resp = await c.post(
                f"/admin/events/{event.id}/{path}",
                data={"display_name": name, **fields},
                headers=ORIGIN,
                cookies=admin_cookie,
                follow_redirects=False,
            )
            assert resp.status_code == 303, resp.text
    async with get_session() as session:
        rooms = list(await session.scalars(select(Room).where(Room.display_name.in_(["主会场", "会议室"]))))
    assert len(rooms) == 2
    assert all(room.jitsi_url and room.jitsi_url.endswith(f"/Voxbento-{event.slug}---{room.id}") for room in rooms)


# ── Pages and saving ───────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_add_room_page_asks_three_steps_without_inline_code(admin_cookie, event_room):
    event, _ = event_room
    async with _client() as c:
        resp = await c.get(f"/admin/events/{event.id}/rooms/new", cookies=admin_cookie)
    assert resp.status_code == 200
    html = resp.text
    for heading in ("The room", "Languages", "Captions in English", "Review"):
        assert heading in html
    assert "Captions &amp; AI" not in html and "How will this room be interpreted?" not in html
    assert "Which other languages can listeners choose?" in html
    assert "How will listeners get each language?" in html
    # Each choice says what it does, in words a listener would use.
    for label in (
        "Interpreter",
        "AI voice",
        "AI captions",
        "A person interprets live",
        "AI translates it as text only",
    ):
        assert label in html
    assert "AI text" not in html
    for value in (INTERPRETER, AI_VOICE, AI_TEXT):
        assert f'value="{value}"' in html
    assert 'value="both"' not in html and 'name="ai_output"' not in html
    assert "Show the speaker&#39;s words on screen" in html or "Show the speaker's words on screen" in html
    assert '<h3 class="rs-engines-title">AI services</h3>' in html
    assert re.search(r"<details data-rs-advanced>", html)  # closed by default
    assert "Whisper (built in)" in html and "OpenAI" not in re.sub(r"also use[^<]*", "", html)
    assert not re.search(r"\sstyle\s*=", html, re.IGNORECASE)
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)


@pytest.mark.anyio
async def test_creating_a_mixed_room(admin_cookie, event_room):
    event, _ = event_room
    data = {
        "display_name": "Track B",
        "spoken_language": "de",
        "languages": ["es", "fr", "ja"],
        "delivery_es": INTERPRETER,
        "delivery_fr": AI_VOICE,
        "delivery_ja": AI_TEXT,
        "speech_engine": "local",
        "translation_engine": "local",
        "voice_engine": "supertonic",
    }
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/new",
            data=data,
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
        assert resp.status_code == 303
        match = re.search(r"/rooms/(\d+)/\?created=1$", resp.headers["location"])
        assert match, resp.headers["location"]
        room_id = int(match.group(1))
        page = await c.get(resp.headers["location"], cookies=admin_cookie)

    room = await _room(room_id)
    assert room.display_name == "Track B"
    assert room.floor_language_code == "de"
    assert room.jitsi_url and room.jitsi_url.endswith(f"/Voxbento-setupcon-TrackB--{room_id}")
    assert await _booth_codes(room_id) == ["es"]
    assert await _ai_codes(room_id) == {"fr", "ja"}
    assert await _voice_codes(room_id) == {"fr"}
    assert room.floor_transcription_enabled and room.floor_transcription_provider == "local"
    assert room.floor_translation_enabled and room.floor_translation_provider == "local"
    assert room.floor_translation_model == "nllb-200-distilled-600M"
    assert room.floor_tts_enabled and room.floor_tts_provider == "supertonic"

    assert "Here&#39;s what&#39;s next" in page.text or "Here's what's next" in page.text
    assert "AI voice" in page.text and "AI captions" in page.text and "Edit languages" in page.text


@pytest.mark.anyio
async def test_interpreters_only_room_without_captions(admin_cookie, event_room):
    event, _ = event_room
    data = {"display_name": "Hall C", "spoken_language": "en", "languages": ["es"], "delivery_es": INTERPRETER}
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/new",
            data=data,
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
    room_id = int(re.search(r"/rooms/(\d+)/", resp.headers["location"]).group(1))
    room = await _room(room_id)
    assert await _booth_codes(room_id) == ["es"]
    assert not room.floor_transcription_enabled
    assert not room.floor_translation_enabled
    assert not room.floor_tts_enabled


@pytest.mark.anyio
async def test_local_translation_stores_names_the_provider_recognizes(admin_cookie, event_room):
    event, _ = event_room
    async with _client() as client:
        response = await client.post(
            f"/admin/events/{event.id}/rooms/new",
            data={
                "display_name": "Local languages",
                "spoken_language": "en",
                "languages": ["bn", "oc"],
                "delivery_bn": AI_TEXT,
                "delivery_oc": AI_TEXT,
                "speech_engine": "local",
                "translation_engine": "local",
            },
            headers=ORIGIN,
            cookies=admin_cookie,
        )
    assert response.status_code == 303
    room_id = int(re.search(r"/rooms/(\d+)/", response.headers["location"]).group(1))
    async with get_session() as session:
        rows = await session.scalars(select(RoomTranslationLanguage).where(RoomTranslationLanguage.room_id == room_id))
        assert {row.language_code: row.language_name for row in rows} == {
            "bn": "Bengali",
            "oc": "Occitan (post 1500)",
        }


@pytest.mark.anyio
async def test_rejected_form_is_shown_again_with_answers(admin_cookie, event_room):
    event, _ = event_room
    data = {"display_name": "Hall D", "spoken_language": "en", "languages": ["es"]}
    async with _client() as c:
        resp = await c.post(f"/admin/events/{event.id}/rooms/new", data=data, headers=ORIGIN, cookies=admin_cookie)
    assert resp.status_code == 400
    assert "Choose Interpreter, AI voice or AI captions for Spanish." in resp.text
    assert 'value="Hall D"' in resp.text
    assert re.search(r'value="es"\s+checked', resp.text)


@pytest.mark.anyio
async def test_creating_requires_same_origin(admin_cookie, event_room):
    event, _ = event_room
    data = {"display_name": "Hall E", "spoken_language": "en", "languages": ["es"], "delivery_es": INTERPRETER}
    async with _client() as c:
        resp = await c.post(f"/admin/events/{event.id}/rooms/new", data=data, cookies=admin_cookie)
    assert resp.status_code == 403


@pytest.mark.anyio
async def test_wizard_returns_to_the_rooms_step(admin_cookie, event_room):
    event, _ = event_room
    async with get_session() as session:
        for i in range(20):
            await create_room(
                session,
                event_id=event.id,
                display_name=f"Existing Hall {i}",
            )

    data = {
        "from": "setup",
        "display_name": "Hall F",
        "spoken_language": "en",
        "languages": ["es"],
        "delivery_es": INTERPRETER,
    }
    async with _client() as c:
        form = await c.get(f"/admin/events/{event.id}/rooms/new?from=setup", cookies=admin_cookie)
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/new",
            data=data,
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
        rooms_step = await c.get(f"/admin/events/{event.id}/setup/rooms?page=2", cookies=admin_cookie)
    assert "Rooms &amp; languages" in form.text and 'name="from" value="setup"' in form.text
    assert resp.headers["location"].endswith(f"/events/{event.id}/setup/rooms?page=2")
    assert "Hall F" in rooms_step.text and "Spanish" in rooms_step.text


@pytest.mark.anyio
async def test_old_booths_step_lands_on_rooms(admin_cookie, event_room):
    event, _ = event_room
    async with _client() as c:
        resp = await c.get(f"/admin/events/{event.id}/setup/booths", cookies=admin_cookie, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith(f"/events/{event.id}/setup/rooms")


@pytest.mark.anyio
async def test_legacy_add_room_form_still_saves(admin_cookie, event_room):
    event, _ = event_room
    async with _client() as client:
        response = await client.post(
            f"/admin/events/{event.id}/setup/rooms",
            data={"display_name": "Legacy form room"},
            cookies=admin_cookie,
        )
        assert response.status_code == 303
        page = await client.get(response.headers["location"], cookies=admin_cookie)
    assert "Legacy form room" in page.text


@pytest.mark.anyio
async def test_editing_opens_with_the_rooms_current_setup(admin_cookie, event_room):
    event, room = event_room
    async with _client() as c:
        resp = await c.get(f"/admin/events/{event.id}/rooms/{room.id}/setup", cookies=admin_cookie)
    assert resp.status_code == 200
    assert 'value="Main Hall"' in resp.text
    assert re.search(r'value="fr"\s+checked', resp.text)
    assert re.search(r'name="delivery_fr" value="interpreter" required\s+checked', resp.text)
    assert "Save changes" in resp.text


@pytest.mark.anyio
async def test_editing_changes_booths_but_keeps_live_ones(admin_cookie, event_room, monkeypatch):
    event, room = event_room
    async with get_session() as s:
        await create_booth(s, event_id=event.id, room_id=room.id, language_code="de", language_name="German")
    monkeypatch.setattr(admin, "_live_booth_codes", lambda slug, room_id, codes: frozenset({"de"}))
    data = {"display_name": "Main Hall", "spoken_language": "en", "languages": ["es"], "delivery_es": INTERPRETER}
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/setup",
            data=data,
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "updated=1" in resp.headers["location"] and "kept_live=de" in resp.headers["location"]
        page = await c.get(resp.headers["location"], cookies=admin_cookie)
    assert await _booth_codes(room.id) == ["de", "es"]
    assert "German booth is live right now" in page.text


@pytest.mark.anyio
async def test_editing_keeps_a_fine_tuned_model_for_the_same_provider(admin_cookie, event_room, monkeypatch):
    monkeypatch.setattr(settings, "local_translation_models", "nllb-200-distilled-600M,custom-local-model")
    event, room = event_room
    async with get_session() as s:
        db_room = await s.get(Room, room.id)
        db_room.floor_translation_provider = "local"
        db_room.floor_translation_model = "custom-local-model"
    data = {
        "display_name": "Main Hall",
        "spoken_language": "en",
        "languages": ["es"],
        "delivery_es": AI_TEXT,
        "speech_engine": "local",
        "translation_engine": "local",
    }
    async with _client() as c:
        await c.post(f"/admin/events/{event.id}/rooms/{room.id}/setup", data=data, headers=ORIGIN, cookies=admin_cookie)
    db_room = await _room(room.id)
    assert db_room.floor_translation_model == "custom-local-model"
    assert db_room.floor_translation_enabled and not db_room.floor_tts_enabled
    assert await _booth_codes(room.id) == []
    assert await _ai_codes(room.id) == {"es"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("saved_provider", "saved_model", "chosen_provider", "target", "status", "expected_model"),
    [
        ("local", "madlad400-3b-mt", "local", "br", 303, "madlad400-3b-mt"),
        ("local", "m2m100_418M", "local", "ak", 400, "m2m100_418M"),
        ("local", "madlad400-3b-mt", "local", "es", 303, "madlad400-3b-mt"),
        ("local", "removed-model", "local", "ak", 303, "nllb-200-distilled-600M"),
        ("openai", "gpt-4o-mini", "local", "ak", 303, "nllb-200-distilled-600M"),
        ("local", "m2m100_418M", "openai", "ak", 303, "gpt-6-luna"),
    ],
)
async def test_guided_edit_checks_the_model_it_saves(
    admin_cookie, event_room, monkeypatch, saved_provider, saved_model, chosen_provider, target, status, expected_model
):
    event, room = event_room
    monkeypatch.setattr(settings, "local_translation_models", "nllb-200-distilled-600M,madlad400-3b-mt,m2m100_418M")
    async with get_session() as s:
        (await s.get(Event, event.id)).encrypted_translation_openai_api_key = encrypt_val("test-key")
        current = await s.get(Room, room.id)
        current.floor_language_code = "en"
        current.floor_translation_enabled = True
        current.floor_translation_provider = saved_provider
        current.floor_translation_model = saved_model
        s.add(RoomTranslationLanguage(room_id=room.id, language_code="es", language_name="Spanish", tts_enabled=False))

    form = {
        "display_name": "Renamed Hall",
        "spoken_language": "en",
        "languages": ["fr", target],
        "delivery_fr": INTERPRETER,
        f"delivery_{target}": AI_TEXT,
        "speech_engine": "local",
        "translation_engine": chosen_provider,
    }
    async with _client() as c:
        c.cookies.update(admin_cookie)
        response = await c.post(f"/admin/events/{event.id}/rooms/{room.id}/setup", data=form, headers=ORIGIN)
    assert response.status_code == status
    current = await _room(room.id)
    assert current.floor_translation_model == expected_model
    if status == 400:
        assert "support Akan" in response.text
        assert current.display_name == "Main Hall"
        assert current.floor_translation_provider == saved_provider
        assert await _ai_codes(room.id) == {"es"}
    else:
        assert current.display_name == "Renamed Hall"
        assert current.floor_translation_provider == chosen_provider
        assert await _ai_codes(room.id) == {target}


@pytest.mark.anyio
async def test_guided_edit_language_support_is_room_specific(admin_cookie, event_room, monkeypatch):
    event, room = event_room
    monkeypatch.setattr(settings, "local_translation_models", "nllb-200-distilled-600M,madlad400-3b-mt")
    async with get_session() as s:
        current = await s.get(Room, room.id)
        current.floor_translation_provider = "local"
        current.floor_translation_model = "madlad400-3b-mt"
        other = await create_room(s, event_id=event.id, display_name="Side Hall")
        other.floor_translation_provider = "local"
        other.floor_translation_model = "nllb-200-distilled-600M"

    async with _client() as c:
        c.cookies.update(admin_cookie)
        for room_id, supports_breton in [(room.id, True), (other.id, False)]:
            page = await c.get(f"/admin/events/{event.id}/rooms/{room_id}/setup")
            assert page.status_code == 200
            support = json.loads(page.text.split("data-translation-support='")[1].split("'")[0])
            assert ("br" in support["local"]) == supports_breton


async def _overlapping_translation_saves(admin_cookie, event_room, monkeypatch, *, guided_first):
    event, room = event_room
    monkeypatch.setattr(settings, "local_translation_models", "nllb-200-distilled-600M,madlad400-3b-mt")
    async with get_session() as session:
        current = await session.get(Room, room.id)
        current.floor_language_code = "en"
        current.floor_translation_enabled = True
        current.floor_translation_provider = "local"
        current.floor_translation_model = "madlad400-3b-mt"
        session.add(
            RoomTranslationLanguage(room_id=room.id, language_code="es", language_name="Spanish", tts_enabled=False)
        )

    path = f"/admin/events/{event.id}/rooms/{room.id}"
    guided = {
        "display_name": room.display_name,
        "spoken_language": "en",
        "languages": ["fr", "br"],
        "delivery_fr": INTERPRETER,
        "delivery_br": AI_TEXT,
        "speech_engine": "local",
        "translation_engine": "local",
    }
    ai = {
        "form_section": "ai",
        "floor_translation_provider": "local",
        "floor_translation_model": "nllb-200-distilled-600M",
    }
    first_loaded = asyncio.Event()
    release = asyncio.Event()
    second_waiting = asyncio.Event()
    load_room = admin.get_room_by_id

    async def pause_first_read(session, room_id):
        loaded = await load_room(session, room_id)
        if room_id == room.id and not first_loaded.is_set():
            first_loaded.set()
            await release.wait()
        return loaded

    # A contended asyncio.Lock binds to this test's event loop.
    lock = asyncio.Lock()
    monkeypatch.setitem(program_ingest.room_locks, room.id, lock)
    acquire = lock.acquire

    async def observe_acquire():
        if lock.locked():
            second_waiting.set()
        return await acquire()

    monkeypatch.setattr(lock, "acquire", observe_acquire)
    monkeypatch.setattr(admin, "get_room_by_id", pause_first_read)
    async with _client() as client, asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        client.cookies.update(admin_cookie)
        requests = [("setup", guided), ("edit", ai)]
        if not guided_first:
            requests.reverse()

        def submit(request):
            endpoint, data = request
            return tasks.create_task(client.post(f"{path}/{endpoint}", data=data, headers=ORIGIN))

        first = submit(requests[0])
        try:
            await first_loaded.wait()
            second = submit(requests[1])
            # If the second save bypasses the lock, let it commit before resuming the first.
            second.add_done_callback(lambda _: second_waiting.set())
            await second_waiting.wait()
        finally:
            release.set()

    return first.result(), second.result()


@pytest.mark.anyio
async def test_ai_settings_wait_for_guided_translation_save(admin_cookie, event_room, monkeypatch):
    first, second = await _overlapping_translation_saves(admin_cookie, event_room, monkeypatch, guided_first=True)
    room_id = event_room[1].id
    assert first.status_code == 303
    assert second.status_code == 400
    assert "support Breton" in second.text
    assert (await _room(room_id)).floor_translation_model == "madlad400-3b-mt"
    assert await _ai_codes(room_id) == {"br"}


@pytest.mark.anyio
async def test_guided_save_waits_for_ai_translation_model_change(admin_cookie, event_room, monkeypatch):
    first, second = await _overlapping_translation_saves(admin_cookie, event_room, monkeypatch, guided_first=False)
    room_id = event_room[1].id
    assert first.status_code == 303
    assert second.status_code == 400
    assert "support Breton" in second.text
    assert (await _room(room_id)).floor_translation_model == "nllb-200-distilled-600M"
    assert await _ai_codes(room_id) == {"es"}


@pytest.mark.anyio
async def test_cannot_set_up_another_events_room(admin_cookie, event_room):
    event, _ = event_room
    async with get_session() as s:
        other = await create_event(s, slug="othercon", display_name="Other")
        other_room = await create_room(s, event_id=other.id, display_name="Elsewhere")
    data = {"display_name": "Taken", "spoken_language": "en", "languages": ["es"], "delivery_es": INTERPRETER}
    async with _client() as c:
        page = await c.get(f"/admin/events/{event.id}/rooms/{other_room.id}/setup", cookies=admin_cookie)
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{other_room.id}/setup", data=data, headers=ORIGIN, cookies=admin_cookie
        )
    assert page.status_code == 404 and resp.status_code == 404
    assert await _booth_codes(other_room.id) == []
    assert (await _room(other_room.id)).display_name == "Elsewhere"


@pytest.mark.anyio
async def test_room_lists_describe_each_rooms_languages(admin_cookie, event_room):
    event, _ = event_room
    async with _client() as c:
        rooms = await c.get(f"/admin/events/{event.id}/rooms/", cookies=admin_cookie)
        detail = await c.get(f"/admin/events/{event.id}/", cookies=admin_cookie)
    for resp in (rooms, detail):
        assert resp.status_code == 200
        assert "French" in resp.text and "delivery-tag--interpreter" in resp.text
        assert f"/events/{event.id}/rooms/new" in resp.text


@pytest.mark.anyio
async def test_load_snapshot_ai_voice_requires_catalog_voice(event_room):
    event, room = event_room
    empty_voice_catalog = room_setup.EngineCatalog(
        speech=(),
        translation=(),
        voice=(),
        locked=(),
    )
    async with get_session() as s:
        db_room = await s.get(Room, room.id)
        snapshot = await room_setup.load_snapshot(s, db_room, empty_voice_catalog)
    assert not snapshot.plan.ai_voice


@pytest.mark.anyio
async def test_editing_with_from_setup_returns_to_wizard_rooms(admin_cookie, event_room):
    event, room = event_room
    async with _client() as c:
        page = await c.get(f"/admin/events/{event.id}/rooms/{room.id}/setup?from=setup", cookies=admin_cookie)
        assert page.status_code == 200
        assert f'href="/admin/events/{event.id}/setup/rooms" class="btn">Cancel</a>' in page.text
        assert 'name="from" value="setup"' in page.text

        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/setup",
            data={
                "display_name": "Main Hall",
                "spoken_language": "en",
                "languages": ["es"],
                "delivery_es": INTERPRETER,
                "from": "setup",
            },
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"].endswith(f"/events/{event.id}/setup/rooms")


@pytest.mark.anyio
async def test_one_room_can_mix_ai_voice_and_ai_text(admin_cookie, event_room):
    event, room = event_room
    data = {
        "display_name": "Main Hall",
        "spoken_language": "en",
        "languages": ["de", "fr"],
        "delivery_de": AI_TEXT,
        "delivery_fr": AI_VOICE,
    }
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/setup", data=data, headers=ORIGIN, cookies=admin_cookie
        )
        assert resp.status_code == 303
        page = await c.get(f"/admin/events/{event.id}/rooms/{room.id}/setup", cookies=admin_cookie)
    db_room = await _room(room.id)
    assert db_room.floor_translation_enabled and db_room.floor_tts_enabled
    assert await _ai_codes(room.id) == {"de", "fr"}
    assert await _voice_codes(room.id) == {"fr"}
    assert await _booth_codes(room.id) == []
    # Reopening the setup shows each language as it was saved.
    assert re.search(r'name="delivery_de" value="ai_text" required\s+checked', page.text)
    assert re.search(r'name="delivery_fr" value="ai_voice" required\s+checked', page.text)

    # Switching French to text only stops its voice without touching German.
    data["delivery_fr"] = AI_TEXT
    async with _client() as c:
        await c.post(f"/admin/events/{event.id}/rooms/{room.id}/setup", data=data, headers=ORIGIN, cookies=admin_cookie)
    assert await _voice_codes(room.id) == set()
    assert not (await _room(room.id)).floor_tts_enabled


@pytest.mark.anyio
async def test_an_old_interpreter_and_ai_language_must_be_chosen_again(admin_cookie, event_room):
    event, room = event_room
    async with get_session() as s:
        db_room = await s.get(Room, room.id)
        db_room.floor_transcription_enabled = True
        db_room.floor_translation_enabled = True
        s.add(RoomTranslationLanguage(room_id=room.id, language_code="fr", language_name="French", enabled=True))
    async with _client() as c:
        page = await c.get(f"/admin/events/{event.id}/rooms/{room.id}/setup", cookies=admin_cookie)
        assert "French used to offer both an interpreter and AI." in page.text
        assert not re.search(r'name="delivery_fr" value="[a-z_]+" required\s+checked', page.text)
        rejected = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/setup",
            data={"display_name": "Main Hall", "spoken_language": "en", "languages": ["fr"]},
            headers=ORIGIN,
            cookies=admin_cookie,
        )
        assert rejected.status_code == 400
        assert "Choose Interpreter, AI voice or AI captions for French." in rejected.text
        saved = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/setup",
            data={
                "display_name": "Main Hall",
                "spoken_language": "en",
                "languages": ["fr"],
                "delivery_fr": INTERPRETER,
            },
            headers=ORIGIN,
            cookies=admin_cookie,
        )
    assert saved.status_code == 303
    assert await _booth_codes(room.id) == ["fr"]
    assert await _ai_codes(room.id) == set()


@pytest.mark.anyio
async def test_unsupported_ai_voice_is_not_saved(admin_cookie, event_room):
    event, room = event_room
    data = {"display_name": "Main Hall", "spoken_language": "en", "languages": ["mr"], "delivery_mr": AI_VOICE}
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/setup", data=data, headers=ORIGIN, cookies=admin_cookie
        )
    assert resp.status_code == 400
    assert "AI voice isn&#39;t supported for Marathi" in resp.text
    assert await _booth_codes(room.id) == ["fr"]


@pytest.mark.anyio
async def test_ai_settings_refuse_a_voice_that_cannot_speak_the_rooms_languages(admin_cookie, event_room):
    """A Thai AI-voice room set up with ElevenLabs cannot be switched to Deepgram, which has no Thai voice."""
    event, room = event_room
    async with get_session() as s:
        saved = await s.get(Event, event.id)
        saved.encrypted_deepgram_api_key = encrypt_val("dg")
        saved.encrypted_elevenlabs_api_key = encrypt_val("xi")
    setup = {
        "display_name": "Main Hall",
        "spoken_language": "en",
        "languages": ["th"],
        "delivery_th": AI_VOICE,
        "voice_engine": "elevenlabs",
    }
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/setup", data=setup, headers=ORIGIN, cookies=admin_cookie
        )
        assert resp.status_code == 303, resp.text
        assert (await _room(room.id)).floor_tts_provider == "elevenlabs"

        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/edit",
            data={"form_section": "ai", "floor_tts_provider": "deepgram"},
            headers={**ORIGIN, "accept": "text/html"},
            cookies=admin_cookie,
        )
    assert resp.status_code == 400
    assert "Deepgram Aura can&#39;t speak Thai" in resp.text
    assert (await _room(room.id)).floor_tts_provider == "elevenlabs"


@pytest.mark.anyio
async def test_full_room_form_checks_the_voice_against_languages_added_in_the_same_save(admin_cookie, event_room):
    """Thai added in the same save as the voice must be checked, though its row is not flushed yet."""
    event, room = event_room
    form = {
        "display_name": "Main Hall",
        "floor_translation_enabled": "on",
        "floor_translation_provider": "openai",
        "floor_translation_model": "gpt-4o-mini",
        "floor_translation_languages": ["th"],
        "floor_tts_enabled": "on",
        "floor_tts_provider": "deepgram",  # unchanged: the room's default
    }
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/edit", data=form, headers=ORIGIN, cookies=admin_cookie
        )
    assert resp.status_code == 400, resp.text
    assert "Deepgram can't speak Thai" in resp.text
    assert await _ai_codes(room.id) == set()


@pytest.mark.parametrize(
    ("saved_enabled", "saved_tts"),
    [(False, True), (True, True)],
    ids=["language-enabled-again", "ai-voice-switched-on"],
)
@pytest.mark.anyio
async def test_full_room_form_checks_languages_that_start_being_spoken(
    admin_cookie, event_room, saved_enabled, saved_tts
):
    """A saved Thai row that becomes spoken in this save (enabled again, or AI voice turned on) is checked."""
    event, room = event_room
    async with get_session() as s:
        s.add(
            RoomTranslationLanguage(
                room_id=room.id, language_code="th", language_name="Thai", enabled=saved_enabled, tts_enabled=saved_tts
            )
        )
    form = {
        "display_name": "Main Hall",
        "floor_translation_enabled": "on",
        "floor_translation_provider": "openai",
        "floor_translation_model": "gpt-4o-mini",
        "floor_translation_languages": ["th"],
        "floor_tts_enabled": "on",  # off before this save
        "floor_tts_provider": "deepgram",  # unchanged
    }
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/edit", data=form, headers=ORIGIN, cookies=admin_cookie
        )
    assert resp.status_code == 400, resp.text
    assert "Deepgram can't speak Thai" in resp.text


@pytest.mark.anyio
async def test_unchanged_voice_and_languages_still_save(admin_cookie, event_room):
    """A room already speaking a language its voice lacks (saved before the rule) keeps saving other settings."""
    event, room = event_room
    async with get_session() as s:
        saved = await s.get(Room, room.id)
        saved.floor_tts_enabled = True
        saved.floor_translation_enabled = True
        s.add(RoomTranslationLanguage(room_id=room.id, language_code="th", language_name="Thai", enabled=True))
    form = {
        "display_name": "Renamed Hall",
        "floor_translation_enabled": "on",
        "floor_translation_provider": "openai",
        "floor_translation_model": "gpt-4o-mini",
        "floor_translation_languages": ["th"],
        "floor_tts_enabled": "on",
        "floor_tts_provider": "deepgram",
    }
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/edit",
            data=form,
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
    assert resp.status_code == 303, resp.text
    assert (await _room(room.id)).display_name == "Renamed Hall"


@pytest.mark.anyio
async def test_saving_drops_the_rooms_cached_voice_settings(admin_cookie, event_room):
    from portal.tts import worker

    event, room = event_room
    worker._config_cache[room.id] = (float("inf"), {"voice_languages": {"fr"}})
    worker._config_cache[room.id + 1] = (float("inf"), None)
    data = {"display_name": "Main Hall", "spoken_language": "en", "languages": ["fr"], "delivery_fr": AI_TEXT}
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/setup", data=data, headers=ORIGIN, cookies=admin_cookie
        )
    assert resp.status_code == 303
    assert room.id not in worker._config_cache
    assert room.id + 1 in worker._config_cache
    worker._config_cache.pop(room.id + 1)


# ── Room page: AI settings and room audio ─────────────────────────────────


async def _create_ai_room(admin_cookie, event) -> int:
    data = {
        "display_name": "AI Hall",
        "spoken_language": "en",
        "languages": ["es", "fr"],
        "delivery_es": AI_VOICE,
        "delivery_fr": AI_TEXT,
        "speech_engine": "local",
        "translation_engine": "local",
        "voice_engine": "supertonic",
    }
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/new",
            data=data,
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
    assert resp.status_code == 303
    return int(re.search(r"/rooms/(\d+)/", resp.headers["location"]).group(1))


@pytest.mark.anyio
async def test_ai_settings_never_switch_languages_or_captions(admin_cookie, event_room):
    event, _ = event_room
    room_id = await _create_ai_room(admin_cookie, event)
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room_id}/edit",
            data={
                "form_section": "ai",
                "floor_transcription_provider": "local",
                "floor_transcription_model": "base",
                "floor_translation_provider": "local",
                "floor_translation_model": "",
                "floor_ai_interpreter_persona": "A developer conference",
                "floor_ai_interpretation_style": "",
                "floor_tts_provider": "supertonic",
                "floor_tts_voice": "f2",
                # Switches from the old page must not do anything here.
                "floor_translation_enabled": "",
                "floor_tts_enabled": "",
                "floor_translation_languages": ["de"],
            },
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
    assert resp.status_code == 303
    room = await _room(room_id)
    assert room.floor_transcription_enabled and room.floor_translation_enabled and room.floor_tts_enabled
    assert await _ai_codes(room_id) == {"es", "fr"}
    assert await _voice_codes(room_id) == {"es"}
    assert room.floor_transcription_model == "base"
    # A blank model means the service's recommended one.
    assert room.floor_translation_model == "nllb-200-distilled-600M"
    assert room.floor_ai_interpreter_persona == "A developer conference"
    assert room.floor_ai_interpretation_style is None
    assert room.floor_ai_vocabulary_enabled is False
    assert room.floor_tts_voice == "F2"


@pytest.mark.anyio
async def test_ai_settings_save_larger_built_in_whisper_sizes(admin_cookie, event_room):
    event, _ = event_room
    room_id = await _create_ai_room(admin_cookie, event)
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{event.id}/rooms/{room_id}/edit",
            data={
                "form_section": "ai",
                "floor_transcription_provider": "local",
                "floor_transcription_model": "large-v3",
            },
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
    assert resp.status_code == 303
    room = await _room(room_id)
    assert room.floor_transcription_provider == "local" and room.floor_transcription_model == "large-v3"


@pytest.mark.anyio
async def test_ai_settings_ignore_services_the_event_cannot_use(admin_cookie, event_room):
    event, _ = event_room
    room_id = await _create_ai_room(admin_cookie, event)
    async with _client() as c:
        await c.post(
            f"/admin/events/{event.id}/rooms/{room_id}/edit",
            data={
                "form_section": "ai",
                "floor_transcription_provider": "openai",  # no key on this event
                "floor_transcription_model": "whisper-1",
                "floor_translation_provider": "anthropic",
                "floor_tts_provider": "deepgram",
                "floor_tts_voice": "Z9",
            },
            headers=ORIGIN,
            cookies=admin_cookie,
        )
    room = await _room(room_id)
    assert room.floor_transcription_provider == "local" and room.floor_transcription_model == "tiny"
    assert room.floor_translation_provider == "local"
    assert room.floor_tts_provider == "supertonic"
    # Fields left out of the form keep their values.
    assert room.floor_ai_vocabulary_enabled is True


@pytest.mark.anyio
async def test_room_page_uses_the_setup_words_and_offers_only_usable_services(admin_cookie, event_room):
    event, _ = event_room
    room_id = await _create_ai_room(admin_cookie, event)
    async with _client() as c:
        page = await c.get(f"/admin/events/{event.id}/rooms/{room_id}/", cookies=admin_cookie)
    html = page.text
    for words in ("Room audio", "AI settings", "How will VoxBento hear this room?", "Glossary", "Female voice 2"):
        assert words in html
    assert 'delivery-tag--ai_text">AI captions<' in html
    # The AI settings panel is not held to the narrow room-panel width (#1444).
    assert 'class="room-panel room-panel--wide rs" id="room-panel-ai"' in html
    for jargon in ("TTS", "Direct Push", "LLM", "Floor Audio", "Floor source", "AI text"):
        assert jargon not in html, jargon
    # Only services the event can use are offered.
    assert 'value="openai"' not in html and 'value="local"' in html


@pytest.mark.anyio
async def test_ai_settings_tab_explains_a_room_without_ai(admin_cookie, event_room):
    event, room = event_room
    async with _client() as c:
        page = await c.get(f"/admin/events/{event.id}/rooms/{room.id}/", cookies=admin_cookie)
    assert (
        "This room doesn&#39;t use captions or AI" in page.text or "This room doesn't use captions or AI" in page.text
    )
    assert 'id="room_ai_form"' not in page.text


async def _captions_only_room(room_id: int) -> None:
    async with get_session() as s:
        room = await s.get(Room, room_id)
        room.floor_transcription_enabled = True
        room.floor_translation_enabled = False


@pytest.mark.anyio
async def test_a_captions_only_room_can_manage_its_glossary(admin_cookie, event_room):
    """The glossary also spells captions correctly (#1164), so a room without AI languages needs it too."""
    event, room = event_room
    await _captions_only_room(room.id)
    async with _client() as c:
        html = (await c.get(f"/admin/events/{event.id}/rooms/{room.id}/", cookies=admin_cookie)).text

    assert 'id="ai-vocabulary-heading"' in html
    assert "Names and terms the captions should spell correctly" in html
    assert "For captions only, use <code>all</code> as target_language" in html
    assert "/ai-vocabulary/upload" in html
    # One switch, in the Captions card, with the marker that lets an unticked box be saved.
    assert html.count('id="floor_ai_vocabulary_enabled"') == 1
    assert 'name="floor_ai_vocabulary_toggle"' in html
    assert "Instructions for the AI translator" not in html


@pytest.mark.anyio
async def test_a_room_with_ai_keeps_its_glossary_switch_with_the_translator_instructions(admin_cookie, event_room):
    event, _ = event_room
    room_id = await _create_ai_room(admin_cookie, event)
    async with _client() as c:
        html = (await c.get(f"/admin/events/{event.id}/rooms/{room_id}/", cookies=admin_cookie)).text

    assert "Names and terms the AI should always translate the same way" in html
    assert "Names and terms the captions should spell correctly" not in html
    assert "Instructions for the AI translator" in html
    assert html.count('id="floor_ai_vocabulary_enabled"') == 1
    assert 'name="floor_ai_vocabulary_toggle"' not in html


@pytest.mark.anyio
async def test_the_glossary_switch_of_a_captions_only_room_is_saved(admin_cookie, event_room):
    event, room = event_room
    await _captions_only_room(room.id)
    url = f"/admin/events/{event.id}/rooms/{room.id}/edit"
    base = {
        "form_section": "ai",
        "floor_transcription_provider": "local",
        "floor_transcription_model": "tiny",
        "floor_ai_vocabulary_toggle": "1",
    }
    async with _client() as c:
        # An unticked checkbox is missing from the form; the marker says the switch was part of it.
        await c.post(url, data=base, headers=ORIGIN, cookies=admin_cookie, follow_redirects=False)
        assert (await _room(room.id)).floor_ai_vocabulary_enabled is False

        await c.post(
            url,
            data={**base, "floor_ai_vocabulary_enabled": "on"},
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
        assert (await _room(room.id)).floor_ai_vocabulary_enabled is True

        # A form that does not carry the switch leaves it alone.
        await c.post(
            url,
            data={"form_section": "ai", "floor_transcription_provider": "local", "floor_transcription_model": "tiny"},
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
        assert (await _room(room.id)).floor_ai_vocabulary_enabled is True


@pytest.mark.anyio
async def test_a_captions_only_room_can_upload_and_see_its_glossary(admin_cookie, event_room):
    event, room = event_room
    await _captions_only_room(room.id)
    csv_content = "source_term,target_language,target_term\nEventyay,all,Eventyay\nMediaMTX,all,MediaMTX\n"
    async with _client() as c:
        upload = await c.post(
            f"/admin/events/{event.id}/rooms/{room.id}/ai-vocabulary/upload",
            data={"import_mode": "append"},
            files={"vocabulary_file": ("glossary.csv", csv_content, "text/csv")},
            headers=ORIGIN,
            cookies=admin_cookie,
            follow_redirects=False,
        )
        assert upload.status_code == 303
        page = await c.get(upload.headers["location"], cookies=admin_cookie)

    assert "Added 2 terms" in page.text
    assert "Eventyay" in page.text and "MediaMTX" in page.text
    assert set(await load_vocabulary_terms(event.slug, room.id, "floor")) == {"Eventyay", "MediaMTX"}


@pytest.mark.parametrize(
    ("fields", "choice"),
    [
        (
            {"floor_source": "program_ingest", "program_key_hash": "k", "program_session_secret_hash": "s"},
            room_setup.AUDIO_DESK,
        ),
        ({}, ""),
        ({"meeting_agent_enabled": True}, room_setup.AUDIO_MEETING),
        ({"floor_source": "program_ingest", "program_key_hash": "k"}, room_setup.AUDIO_ENCODER),
        ({"floor_source": "program_ingest", "program_session_secret_hash": "s"}, room_setup.AUDIO_DESK),
        # Forwarding to YouTube opens the YouTube guide, which holds the forwarding controls (#1087).
        ({"floor_source": "program_ingest", "program_ingest_mode": "rtmps_relay", "program_key_hash": "k"}, "youtube"),
        ({"floor_source": "program_ingest", "program_ingest_mode": "rtmps_relay"}, "youtube"),
        # A linked broadcast heard through streaming software or the browser sender.
        (
            {
                "floor_source": "program_ingest",
                "program_ingest_mode": "rtmps",
                "program_key_hash": "k",
                "youtube_broadcast_id": "Broadcast01",
            },
            "youtube",
        ),
        (
            {"floor_source": "program_ingest", "program_session_secret_hash": "s", "youtube_broadcast_id": "B"},
            "youtube",
        ),
        # The browser sender keeps an earlier WHIP token: still the tab route.
        (
            {
                "floor_source": "program_ingest",
                "program_key_hash": "k",
                "program_session_secret_hash": "s",
                "youtube_broadcast_id": "B",
            },
            "youtube",
        ),
        # A WHIP encoder has no route in the guide, so it stays on the streaming-software card.
        ({"floor_source": "program_ingest", "program_key_hash": "k", "youtube_broadcast_id": "B"}, "encoder"),
        # A linked broadcast with no source yet.
        ({"youtube_broadcast_id": "Broadcast01"}, "youtube"),
        # Without a broadcast, an extra destination is still streaming software.
        ({"floor_source": "program_ingest", "program_ingest_mode": "rtmps", "program_key_hash": "k"}, "encoder"),
        # The meeting wins over a broadcast that is merely linked.
        ({"meeting_agent_enabled": True, "youtube_broadcast_id": "Broadcast01"}, room_setup.AUDIO_MEETING),
        # A relay mode left behind after switching back to the meeting does not reopen YouTube.
        ({"program_ingest_mode": "rtmps_relay"}, ""),
    ],
)
def test_room_audio_tab_opens_on_the_source_in_use(fields, choice):
    room = Room(
        event_id=1,
        display_name="Hall",
        floor_source="jitsi_bot",
        program_ingest_mode="whip",
        meeting_agent_enabled=False,
    )
    for key, value in fields.items():
        setattr(room, key, value)
    assert room_setup.room_audio_choice(room) == choice


@pytest.mark.parametrize(
    ("fields", "feed"),
    [
        ({}, ""),
        ({"meeting_agent_enabled": True, "youtube_broadcast_id": "B"}, room_setup.AUDIO_MEETING),
        # Forwarding to YouTube or a linked broadcast: the booth still hears the encoder or the desk.
        ({"floor_source": "program_ingest", "program_ingest_mode": "rtmps_relay", "program_key_hash": "k"}, "encoder"),
        (
            {
                "floor_source": "program_ingest",
                "program_ingest_mode": "rtmps",
                "program_key_hash": "k",
                "youtube_broadcast_id": "B",
            },
            "encoder",
        ),
        ({"floor_source": "program_ingest", "program_session_secret_hash": "s", "youtube_broadcast_id": "B"}, "desk"),
        ({"youtube_broadcast_id": "B"}, ""),
    ],
)
def test_floor_feed_names_the_source_not_the_youtube_guide(fields, feed):
    room = Room(
        event_id=1,
        display_name="Hall",
        floor_source="jitsi_bot",
        program_ingest_mode="whip",
        meeting_agent_enabled=False,
    )
    for key, value in fields.items():
        setattr(room, key, value)
    assert room_setup.floor_feed_choice(room) == feed


@pytest.mark.parametrize(
    ("fields", "route"),
    [
        ({}, ""),
        ({"floor_source": "program_ingest", "program_ingest_mode": "rtmps_relay"}, room_setup.YOUTUBE_ROUTE_FORWARD),
        ({"floor_source": "program_ingest", "program_ingest_mode": "rtmps", "program_key_hash": "k"}, "multi"),
        ({"floor_source": "program_ingest", "program_session_secret_hash": "s"}, room_setup.YOUTUBE_ROUTE_TAB),
        (
            {"floor_source": "program_ingest", "program_key_hash": "k", "program_session_secret_hash": "s"},
            room_setup.YOUTUBE_ROUTE_TAB,
        ),
        ({"floor_source": "program_ingest", "program_ingest_mode": "whip", "program_key_hash": "k"}, ""),
        ({"floor_source": "jitsi_bot", "program_ingest_mode": "rtmps_relay"}, ""),
    ],
)
def test_youtube_guide_opens_on_the_route_in_use(fields, route):
    room = Room(event_id=1, display_name="Hall", floor_source="jitsi_bot", program_ingest_mode="whip")
    for key, value in fields.items():
        setattr(room, key, value)
    assert room_setup.youtube_route(room) == route


@pytest.mark.anyio
async def test_room_page_offers_the_youtube_guide_over_the_existing_controls(admin_cookie, event_room):
    event, _ = event_room
    room_id = await _create_ai_room(admin_cookie, event)
    async with _client() as c:
        page = await c.get(f"/admin/events/{event.id}/rooms/{room_id}/", cookies=admin_cookie)
    html = page.text
    assert 'value="youtube"' in html
    assert 'data-audio-panel="youtube"' in html
    assert "From a YouTube stream" in html
    assert "/static/js/youtube-source.js" in html
    page_tree = _PageTree()
    page_tree.feed(html)
    # The guide reuses the streaming-software card and the YouTube block: each exists exactly once.
    for element_id in ("program-ingest", "youtube-source", "program-mode-relay"):
        assert page_tree.ids.count(element_id) == 1, element_id
    # The forwarding route states the outage trade-off, and the tab route links the sender on the tab source.
    assert "a VoxBento outage also interrupts your YouTube stream" in html
    assert f"/rooms/{room_id}/sender/?source=tab" in html
    # No inline script anywhere in the guide: only module files.
    assert page_tree.guide_scripts == []


class _PageTree(HTMLParser):
    """Element ids on the page, and any inline script inside the YouTube guide."""

    def __init__(self):
        super().__init__()
        self.ids: list[str] = []
        self.guide_scripts: list[dict] = []
        self._guide_depth = 0  # open elements inside #youtube-source, 0 outside it

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if "id" in values:
            self.ids.append(values["id"])
        if self._guide_depth:
            if tag == "script" and not values.get("src"):
                self.guide_scripts.append(values)
            if tag not in _VOID_TAGS:
                self._guide_depth += 1
        elif values.get("id") == "youtube-source":
            self._guide_depth = 1

    def handle_endtag(self, tag):
        if self._guide_depth and tag not in _VOID_TAGS:
            self._guide_depth -= 1


_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


def test_guided_translation_defaults_are_offered_and_not_retired():
    from portal.translations.constants import RETIRED_TRANSLATION_MODELS, TRANSLATION_MODELS

    for provider, model, _label, _key in room_setup._TRANSLATION_ENGINES:
        assert model in TRANSLATION_MODELS[provider], (provider, model)
        assert model not in RETIRED_TRANSLATION_MODELS, (provider, model)
