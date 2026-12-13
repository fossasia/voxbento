"""Guided room setup: the spoken language, listener languages and how each is delivered.

One form describes a room in plain terms (who speaks, which languages listeners pick,
whether each uses an interpreter, an AI voice or AI captions, and optional captions of the
speaker's own words) and this
module turns it into the booths and floor caption/translation/voice settings the rest
of VoxBento runs on. The same plan creates a room and edits an existing one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from importlib.util import find_spec

import pycountry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import FormData

from portal.booth_identity import parse_booth_id, validate_language_code
from portal.config import settings
from portal.database import create_booth, delete_booth, get_session, list_booths_for_room
from portal.models import DBBooth, Event, Room, RoomTranslationLanguage
from portal.program_relay import RELAY_MODE, RTMPS_MODE, WHIP_MODE
from portal.roles import INTERPRETER
from portal.transcription.constants import ALLOWED_MODELS, ProviderEnum
from portal.translations.constants import LIBRETRANSLATE_MODEL_ID, TranslationProviderEnum
from portal.translations.model_languages import supported_languages, unsupported_languages
from portal.tts.constants import DEEPGRAM_VOICE_MAPPING, ELEVENLABS_SUPPORTED_LANGS, SUPERTONIC_SUPPORTED_LANGS
from portal.utils import _make_jitsi_url, default_meeting_name

AI_VOICE = "ai_voice"
AI_TEXT = "ai_text"
BOTH = "both"  # Existing dual deliveries require an explicit choice when edited.
DELIVERIES = (INTERPRETER, AI_VOICE, AI_TEXT)
# The words the setup form and the room page both use for each delivery, so a person
# sees one name for one thing everywhere. AI_TEXT keeps its stored value.
DELIVERY_LABELS = {
    INTERPRETER: "Interpreter",
    AI_VOICE: "AI voice",
    AI_TEXT: "AI captions",
}
DELIVERY_HINTS = {
    INTERPRETER: "A person interprets live",
    AI_VOICE: "AI translates and speaks it",
    AI_TEXT: "AI translates it as text only",
}
# Said once under the question, for what the buttons can't say.
DELIVERY_EXPLANATIONS = "AI voice also shows the translation as text."

# Supertonic's preset voices, by stored value.
VOICE_PRESETS: tuple[tuple[str, str], ...] = tuple(
    [(f"F{n}", f"Female voice {n}") for n in range(1, 6)] + [(f"M{n}", f"Male voice {n}") for n in range(1, 6)]
)

# Room-level answer to "How will this room be interpreted?". "both" lets each
# language choose; the other two apply one delivery to every language.
MODE_INTERPRETERS = "interpreters"
MODE_AI = "ai"
MODE_BOTH = "both"
MODES = (MODE_INTERPRETERS, MODE_AI, MODE_BOTH)

MAX_ROOM_NAME = 200
MAX_LANGUAGES = 40

COMMON_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("en", "English"),
    ("es", "Spanish"),
    ("fr", "French"),
    ("de", "German"),
    ("zh", "Chinese"),
    ("ar", "Arabic"),
    ("pt", "Portuguese"),
    ("ru", "Russian"),
    ("ja", "Japanese"),
    ("hi", "Hindi"),
    ("it", "Italian"),
    ("ko", "Korean"),
    ("nl", "Dutch"),
    ("tr", "Turkish"),
    ("pl", "Polish"),
    ("uk", "Ukrainian"),
    ("vi", "Vietnamese"),
    ("id", "Indonesian"),
    ("th", "Thai"),
    ("sv", "Swedish"),
)


def _build_language_names() -> dict[str, str]:
    names: dict[str, str] = {}
    for lang in pycountry.languages:
        code = getattr(lang, "alpha_2", None)
        if code:
            # Prefer the everyday name ("Greek" over "Modern Greek (1453-)").
            names[code] = getattr(lang, "common_name", None) or re.sub(r"\s*\(.*\)$", "", lang.name)
    names.update(dict(COMMON_LANGUAGES))
    return names


LANGUAGE_NAMES: dict[str, str] = _build_language_names()
ALL_LANGUAGES: tuple[tuple[str, str], ...] = tuple(sorted(LANGUAGE_NAMES.items(), key=lambda item: item[1]))


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code.upper())


# ── Two-way booths ───────────────────────────────────────────────────────
# A two-way booth also interprets back into the room's spoken language (#1397), e.g. a Thai
# booth that answers a question asked in Thai into English. Its return language has its own
# channel, so the same rules keep one publisher per channel wherever it is set.


class ReturnLanguageInUse(ValueError):
    """A booth would lose the return language it is interpreting into right now."""


def two_way_language(spoken_language: str | None) -> str | None:
    """The language a two-way booth in a room with this spoken language interprets back into, or None."""
    if not spoken_language:
        return None
    try:
        code = validate_language_code(spoken_language)
    except ValueError:
        return None
    return None if code == "floor" else code


def return_language_error(
    return_code: str,
    *,
    booth_language: str,
    spoken_language: str | None,
    other_booth_languages: Iterable[str],
) -> str | None:
    """Why *return_code* can't be the return language of a booth, or None when it can."""
    spoken = two_way_language(spoken_language)
    if spoken is None:
        return "A booth can only be two-way once the room's spoken language is set."
    if return_code != spoken:
        return f"A two-way booth interprets back into the room's spoken language, {language_name(spoken)}."
    if return_code == booth_language:
        return f"The {language_name(booth_language)} booth already interprets into {language_name(spoken)}."
    if return_code in set(other_booth_languages):
        return f"This room already has its own {language_name(spoken)} booth, so another booth can't interpret into it."
    return None


async def return_language_owner(
    session: AsyncSession, room_id: int, language_code: str, among: Iterable[str] | None = None
) -> DBBooth | None:
    """A booth in the room that interprets back into *language_code*, if any; only booths in *among* when given."""
    query = select(DBBooth).where(DBBooth.room_id == room_id, DBBooth.return_language_code == language_code)
    if among is not None:
        query = query.where(DBBooth.language_code.in_(list(among)))
    return await session.scalar(query)


def return_owner_error(owner: DBBooth) -> str:
    return (
        f"The {owner.language_name} booth interprets back into {language_name(owner.return_language_code or '')}, "
        "so this room can't have a booth for that language."
    )


async def booth_return_language(
    session: AsyncSession, event_slug: str, room_id: int, language_code: str
) -> tuple[str, str] | None:
    """The booth's return language as (code, name) while it is still a valid one, else None.

    Checked again for each switch, so a two-way setting that a later edit made invalid can't
    put two booths on one channel.
    """
    room = await session.scalar(
        select(Room).join(Event).where(Event.slug == event_slug, Event.deleted_at.is_(None), Room.id == room_id)
    )
    if room is None:
        return None
    room_booths = await list_booths_for_room(session, room_id)
    booth = next((b for b in room_booths if b.language_code == language_code), None)
    if booth is None or booth.return_language_code is None:
        return None
    others = [b.language_code for b in room_booths if b.id != booth.id]
    error = return_language_error(
        booth.return_language_code,
        booth_language=booth.language_code,
        spoken_language=room.floor_language_code,
        other_booth_languages=others,
    )
    return None if error else (booth.return_language_code, language_name(booth.return_language_code))


async def load_booth_return_language(booth_id: str) -> tuple[str, str] | None:
    """``booth_return_language`` for a registry booth id, in its own session."""
    try:
        event_slug, room_id, language_code = parse_booth_id(booth_id)
    except ValueError:
        return None
    async with get_session() as session:
        return await booth_return_language(session, event_slug, room_id, language_code)


async def drop_mismatched_returns(
    session: AsyncSession, room_id: int, spoken_language: str | None, outputting: Iterable[str] = ()
) -> tuple[str, ...]:
    """Take two-way off the booths whose return language is no longer the room's spoken language.

    *outputting* are the booth languages interpreting into their return language right now:
    one of those losing it raises ``ReturnLanguageInUse`` and nothing is changed.
    Returns the booth languages that stopped being two-way.
    """
    spoken = two_way_language(spoken_language)
    live = set(outputting)
    stale = [
        booth
        for booth in await list_booths_for_room(session, room_id)
        if booth.return_language_code is not None and booth.return_language_code != spoken
    ]
    for booth in stale:
        if booth.language_code in live:
            raise ReturnLanguageInUse(
                f"The {booth.language_name} booth is interpreting into "
                f"{language_name(booth.return_language_code or '')} right now. Ask its interpreter to switch "
                f"back to {booth.language_name}, then save again."
            )
    for booth in stale:
        booth.return_language_code = None
    return tuple(booth.language_code for booth in stale)


# ── AI engines ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Engine:
    provider: str
    model: str
    label: str
    note: str


@dataclass(frozen=True)
class EngineCatalog:
    """The engines an event can use right now, recommended first, and the providers still locked."""

    speech: tuple[Engine, ...]
    translation: tuple[Engine, ...]
    voice: tuple[Engine, ...]
    locked: tuple[str, ...]
    unavailable: tuple[str, ...] = ()
    # The part of `locked` that is a speech or a translation service, for the pages that show only one kind.
    locked_speech: tuple[str, ...] = ()
    locked_translation: tuple[str, ...] = ()
    # Why a provider the server can't run is missing, by provider, so a saved booth can say so.
    unavailable_reasons: dict[str, str] = field(default_factory=dict)

    @property
    def voice_support(self) -> dict[str, list[str]]:
        """The languages each available voice service can speak, for the setup form."""
        return {engine.provider: sorted(voice_languages_for(engine.provider)) for engine in self.voice}

    @property
    def locked_voice_support(self) -> dict[str, list[str]]:
        """Languages spoken by keyed voice services that aren't unlocked on this event yet."""
        return {
            _BRANDS[provider]: sorted(voice_languages_for(provider))
            for provider in ("elevenlabs", "deepgram")
            if self.find("voice", provider) is None and _BRANDS[provider] in self.locked
        }

    @property
    def translation_support(self) -> dict[str, list[str]]:
        """The languages of each translation service that has a fixed list, for the setup form.

        A service that is missing here translates any language.
        """
        support = {engine.provider: supported_languages(engine.provider, engine.model) for engine in self.translation}
        return {provider: codes for provider, codes in support.items() if codes is not None}

    def translation_unfit(self, language_codes: Iterable[str | None]) -> set[str]:
        """The translation services that cannot handle every one of these languages."""
        codes = list(language_codes)
        return {
            engine.provider
            for engine in self.translation
            if unsupported_languages(engine.provider, engine.model, codes)
        }

    def translation_hidden(self, language_codes: Iterable[str | None]) -> set[str]:
        """The unfit services a settings page leaves out of its service picker.

        None when no service fits: hiding them all would leave the picker empty, and saving
        one still explains which language it cannot translate.
        """
        unfit = self.translation_unfit(language_codes)
        return unfit if len(unfit) < len(self.translation) else set()

    def find(self, kind: str, provider: str) -> Engine | None:
        return next((e for e in getattr(self, kind) if e.provider == provider), None)


def voice_languages_for(provider: str) -> Iterable[str]:
    if provider == "deepgram":
        return DEEPGRAM_VOICE_MAPPING
    if provider == "elevenlabs":
        return ELEVENLABS_SUPPORTED_LANGS
    return SUPERTONIC_SUPPORTED_LANGS


_KEY_ADDED = "uses your API key"
_SELF_HOSTED = "free, downloads the first time it's used"
_ADMIN_DOWNLOADS = "free, an Admin downloads it first"
_SERVER_MODEL = "runs on this server's own AI model"

# (provider, default model, label, event key attribute). Cloud first: they are faster
# and more accurate than the self-hosted fallback when the event has a key for them.
_SPEECH_ENGINES = (
    ("deepgram", "nova-3", "Deepgram Nova", "encrypted_deepgram_api_key"),
    ("elevenlabs", "scribe_v2_realtime", "ElevenLabs Scribe", "encrypted_elevenlabs_api_key"),
    ("openai", "whisper-1", "OpenAI Whisper", "encrypted_openai_api_key"),
    ("atlascloud", "bytedance/seed-asr-2.0", "Atlas Cloud Seed ASR", "encrypted_atlascloud_api_key"),
    ("nvidia", "parakeet-rnnt", "NVIDIA Parakeet", "encrypted_nvidia_api_key"),
)
_TRANSLATION_ENGINES = (
    ("openai", "gpt-4o-mini", "OpenAI", "encrypted_translation_openai_api_key"),
    ("anthropic", "claude-3-5-haiku-20241022", "Anthropic Claude", "encrypted_anthropic_api_key"),
    ("gemini", "gemini-2.5-flash", "Google Gemini", "encrypted_gemini_api_key"),
    ("groq", "openai/gpt-oss-120b", "Groq", "encrypted_groq_api_key"),
    ("openrouter", "meta-llama/llama-3.3-70b-instruct", "OpenRouter", "encrypted_openrouter_api_key"),
)


# The caption models each speech service offers, with a plain description, recommended first.
SPEECH_MODELS: dict[str, tuple[tuple[str, str], ...]] = {
    "deepgram": (
        ("nova-3", "Nova 3, most accurate, uses the glossary"),
        ("nova-2", "Nova 2"),
    ),
    "elevenlabs": (("scribe_v2_realtime", "Scribe v2, streaming"),),
    "openai": (
        ("whisper-1", "Whisper"),
        ("gpt-4o-mini-transcribe", "GPT-4o mini transcribe"),
        ("gpt-4o-transcribe", "GPT-4o transcribe, more accurate"),
        ("gpt-realtime-whisper", "Realtime Whisper, lowest delay"),
        ("gpt-live-transcribe", "GPT live transcribe, streaming"),
    ),
    "atlascloud": (("bytedance/seed-asr-2.0", "Seed ASR 2.0"),),
    "nvidia": (("parakeet-rnnt", "Parakeet RNNT"), ("parakeet-ctc", "Parakeet CTC")),
    "local": (
        ("tiny", "Tiny, fastest"),
        ("base", "Base, more accurate but slower"),
        ("small", "Small, more accurate again"),
        ("medium", "Medium, needs a strong server"),
        ("large-v2", "Large v2, very accurate but slow"),
        ("large-v3", "Large v3, the most accurate and the slowest"),
    ),
}


def booth_speech_models() -> dict[str, tuple[tuple[str, str], ...]]:
    """The caption models a booth can save: the room's list limited to what a booth accepts."""
    return {
        provider: tuple((value, label) for value, label in options if value in ALLOWED_MODELS[ProviderEnum(provider)])
        for provider, options in SPEECH_MODELS.items()
    }


_BRANDS = {
    "deepgram": "Deepgram",
    "elevenlabs": "ElevenLabs",
    "openai": "OpenAI",
    "atlascloud": "Atlas Cloud",
    "nvidia": "NVIDIA",
    "anthropic": "Anthropic",
    "gemini": "Google Gemini",
    "groq": "Groq",
    "openrouter": "OpenRouter",
    "self_hosted": "Self-hosted LLM",
    "libretranslate": "LibreTranslate",
}


def brand_name(provider: str) -> str:
    """The proper name of a provider ("OpenAI", "ElevenLabs"), for a provider that is no longer offered."""
    return _BRANDS.get(provider, provider.capitalize())


def server_unavailable_reason(provider: str) -> str | None:
    """Why this server cannot run a speech service whatever the event's keys are, or None when it can."""
    if provider == "nvidia" and (find_spec("riva") is None or not settings.nvidia_function_id):
        return "NVIDIA needs the server's nvidia extra and NVIDIA_FUNCTION_ID"
    return None


def engine_catalog(event: Event) -> EngineCatalog:
    """List the engines this event can use, so the setup only offers choices that will work."""
    speech: list[Engine] = []
    translation: list[Engine] = []
    voice: list[Engine] = []
    locked: list[str] = []
    locked_speech: list[str] = []
    locked_translation: list[str] = []
    unavailable: list[str] = []
    unavailable_reasons: dict[str, str] = {}

    for provider, model, label, key_attr in _SPEECH_ENGINES:
        reason = server_unavailable_reason(provider)
        if reason:
            unavailable.append(reason)
            unavailable_reasons[provider] = reason
            continue
        # Cloud speech recognition also needs the event's switch (see program_ingest.pipeline_problem).
        if getattr(event, key_attr) and event.transcription_api_enabled:
            speech.append(Engine(provider, model, label, _KEY_ADDED))
        else:
            locked.append(_BRANDS[provider])
            locked_speech.append(_BRANDS[provider])
    speech.append(Engine("local", "tiny", "Whisper (built in)", _SELF_HOSTED))

    for provider, model, label, key_attr in _TRANSLATION_ENGINES:
        if getattr(event, key_attr):
            translation.append(Engine(provider, model, label, _KEY_ADDED))
        else:
            locked.append(_BRANDS[provider])
            locked_translation.append(_BRANDS[provider])
    default_local_model = settings.local_translation_model_or_default(None)
    if default_local_model:
        translation.append(Engine("local", default_local_model, "Built-in translator", _ADMIN_DOWNLOADS))
    else:
        reason = "Built-in translator needs LOCAL_TRANSLATION_MODELS"
        unavailable.append(reason)
        unavailable_reasons["local"] = reason
    # After the built-in translator so new rooms keep it as the default; the operator's server may be slow or stopped.
    if settings.self_hosted_llm_enabled:
        translation.append(
            Engine("self_hosted", settings.self_hosted_llm_model_list[0], "Self-hosted LLM", _SERVER_MODEL)
        )
    elif settings.self_hosted_llm_base_url:
        unavailable.append("Self-hosted LLM needs SELF_HOSTED_LLM_MODELS")
    if settings.libretranslate_enabled:
        translation.append(
            Engine(
                TranslationProviderEnum.LIBRETRANSLATE.value,
                LIBRETRANSLATE_MODEL_ID,
                "LibreTranslate",
                _SERVER_MODEL,
            )
        )

    if event.encrypted_deepgram_api_key:
        voice.append(Engine("deepgram", "aura", "Deepgram Aura", _KEY_ADDED))
    else:
        locked.append(_BRANDS["deepgram"])
    if event.encrypted_elevenlabs_api_key:
        # Deepgram Aura has no Thai voice; Eleven v4 speaks Thai and 90+ other languages.
        voice.append(Engine("elevenlabs", "eleven_v4", "ElevenLabs v4", _KEY_ADDED))
    else:
        locked.append(_BRANDS["elevenlabs"])
    if find_spec("supertonic") is not None:
        voice.append(Engine("supertonic", "supertonic", "Supertonic (built in)", _SELF_HOSTED))
    else:
        unavailable.append("Supertonic needs the server's supertonic extra")

    return EngineCatalog(
        tuple(speech),
        tuple(translation),
        tuple(voice),
        tuple(dict.fromkeys(locked)),
        tuple(unavailable),
        tuple(locked_speech),
        tuple(locked_translation),
        unavailable_reasons,
    )


# ── The plan ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RoomPlan:
    display_name: str
    spoken_language: str
    languages: tuple[tuple[str, str], ...]
    captions: bool
    speech_engine: str
    translation_engine: str
    voice_engine: str
    # Interpreter languages whose booth also interprets back into the spoken language (#1397).
    two_way: tuple[str, ...] = ()

    @property
    def interpreter_languages(self) -> tuple[str, ...]:
        return tuple(code for code, delivery in self.languages if delivery in (INTERPRETER, BOTH))

    @property
    def ai_languages(self) -> tuple[str, ...]:
        return tuple(code for code, delivery in self.languages if delivery in (AI_VOICE, AI_TEXT, BOTH))

    @property
    def voice_languages(self) -> tuple[str, ...]:
        return tuple(code for code, delivery in self.languages if delivery == AI_VOICE)

    @property
    def ai_voice(self) -> bool:
        return bool(self.voice_languages)

    @property
    def uses_speech_recognition(self) -> bool:
        return self.captions or bool(self.ai_languages)

    @property
    def deliveries(self) -> dict[str, str]:
        return dict(self.languages)


@dataclass(frozen=True)
class RoomSnapshot:
    """What a room has now: its plan and which human booths are live."""

    plan: RoomPlan
    booth_codes: tuple[str, ...]
    live_booth_codes: frozenset[str] = field(default_factory=frozenset)


def room_mode(languages: Sequence[tuple[str, str]]) -> str:
    deliveries = {delivery for _, delivery in languages}
    if deliveries == {INTERPRETER}:
        return MODE_INTERPRETERS
    if deliveries and deliveries <= {AI_VOICE, AI_TEXT}:
        return MODE_AI
    return MODE_BOTH if deliveries else ""


def _first(engines: Sequence[Engine]) -> str:
    return engines[0].provider if engines else ""


def blank_plan(catalog: EngineCatalog) -> RoomPlan:
    return RoomPlan(
        display_name="",
        spoken_language="en",
        languages=(),
        captions=False,
        speech_engine=_first(catalog.speech),
        translation_engine=_first(catalog.translation),
        voice_engine=_first(catalog.voice),
    )


def _available_or_first(engines: Sequence[Engine], current: str | None) -> str:
    if current and any(e.provider == current for e in engines):
        return current
    return _first(engines)


async def load_snapshot(
    session: AsyncSession, room: Room, catalog: EngineCatalog, live_codes: Iterable[str] = ()
) -> RoomSnapshot:
    """Describe an existing room as a plan, so the setup form opens with what it has today."""
    booths = await list_booths_for_room(session, room.id)
    booth_codes = tuple(b.language_code for b in booths)
    ai_rows = {}
    if room.floor_translation_enabled:
        rows = await session.scalars(
            select(RoomTranslationLanguage)
            .where(RoomTranslationLanguage.room_id == room.id, RoomTranslationLanguage.enabled.is_(True))
            .order_by(RoomTranslationLanguage.id)
        )
        ai_rows = {row.language_code: row for row in rows}
    languages: list[tuple[str, str]] = []
    for code in dict.fromkeys((*booth_codes, *ai_rows)):
        if code in booth_codes:
            delivery = BOTH if code in ai_rows else INTERPRETER
        else:
            delivery = AI_VOICE if room.floor_tts_enabled and ai_rows[code].tts_enabled else AI_TEXT
        languages.append((code, delivery))
    spoken = two_way_language(room.floor_language_code)
    plan = RoomPlan(
        display_name=room.display_name,
        spoken_language=room.floor_language_code or "en",
        languages=tuple(languages),
        captions=room.floor_transcription_enabled,
        speech_engine=_available_or_first(catalog.speech, room.floor_transcription_provider),
        translation_engine=_available_or_first(catalog.translation, room.floor_translation_provider),
        voice_engine=_available_or_first(catalog.voice, room.floor_tts_provider),
        two_way=tuple(b.language_code for b in booths if spoken and b.return_language_code == spoken),
    )
    return RoomSnapshot(plan, booth_codes, frozenset(live_codes))


def parse_plan(
    form: FormData,
    catalog: EngineCatalog,
    *,
    existing_booth_codes: Iterable[str] = (),
    outputting: Iterable[str] = (),
    spoken_now: str | None = None,
    live_booth_codes: Iterable[str] = (),
    floor_pick: str | None = None,
    floor_held: str | None = None,
) -> tuple[RoomPlan, tuple[str, ...]]:
    """Read the setup form. Always returns a plan (to re-show the form) plus any errors.

    *outputting* are the booth languages interpreting into their return language right now,
    the room's spoken language *spoken_now*: they must stay two-way into that same language.
    *live_booth_codes* are booths the save keeps even if they are no longer chosen.
    *floor_pick* is Mission Control's floor language and *floor_held* a two-way booth's, either on the floor now.
    """
    errors: list[str] = []
    existing_booths = set(existing_booth_codes)

    display_name = str(form.get("display_name", "")).strip()[:MAX_ROOM_NAME]
    if not display_name:
        errors.append("Give the room a name.")

    spoken = str(form.get("spoken_language", "")).strip().lower()
    if spoken not in LANGUAGE_NAMES:
        errors.append("Choose the language spoken in the room.")

    languages: list[tuple[str, str]] = []
    for raw in form.getlist("languages"):
        code = str(raw).strip().lower()
        if not code or code in dict(languages):
            continue
        if code not in LANGUAGE_NAMES:
            errors.append("One of the chosen languages isn't recognised.")
            continue
        if code == spoken and code not in existing_booths:
            # Listeners already hear the room's own language; it needs no channel.
            continue
        delivery = str(form.get(f"delivery_{code}", "")).strip()
        if delivery not in DELIVERIES:
            errors.append(f"Choose Interpreter, AI voice or AI captions for {language_name(code)}.")
            delivery = ""
        languages.append((code, delivery))
    if len(languages) > MAX_LANGUAGES:
        errors.append(f"A room can offer up to {MAX_LANGUAGES} languages.")
        languages = languages[:MAX_LANGUAGES]

    ai_languages = any(delivery in (AI_VOICE, AI_TEXT, BOTH) for _, delivery in languages)
    # AI interpretation is made from the live captions, so they are on whenever it is.
    captions = form.get("captions") == "on" or ai_languages
    if not languages and not captions:
        errors.append("Choose at least one listener language, or turn on captions.")

    spoken_language = spoken if spoken in LANGUAGE_NAMES else "en"
    # Each checkbox carries the spoken language it was shown for, so a box ticked for
    # English doesn't turn into "two-way with French" when the spoken language changes.
    two_way = tuple(
        code
        for code, delivery in languages
        if delivery == INTERPRETER and str(form.get(f"two_way_{code}", "")) == spoken_language
    )
    # A live booth stays in the room even when it is no longer chosen.
    booth_codes = {code for code, delivery in languages if delivery in (INTERPRETER, BOTH)} | set(live_booth_codes)
    for code in two_way:
        error = return_language_error(
            spoken_language,
            booth_language=code,
            spoken_language=spoken_language,
            other_booth_languages=booth_codes - {code},
        )
        if error:
            errors.append(error)
    keeps_return = set(two_way) if spoken_language == spoken_now else set()
    for code in sorted(set(outputting) - keeps_return):
        errors.append(
            f"The {language_name(code)} booth is interpreting into another language right now. "
            f"Ask its interpreter to switch back to {language_name(code)}, then save again."
        )

    plan = RoomPlan(
        display_name=display_name,
        spoken_language=spoken_language,
        languages=tuple(languages),
        captions=captions,
        speech_engine=str(form.get("speech_engine", _first(catalog.speech))).strip(),
        translation_engine=str(form.get("translation_engine", _first(catalog.translation))).strip(),
        voice_engine=str(form.get("voice_engine", _first(catalog.voice))).strip(),
        two_way=two_way,
    )

    if plan.uses_speech_recognition and catalog.find("speech", plan.speech_engine) is None:
        errors.append("Choose a service to make the captions.")
    if ai_languages and catalog.find("translation", plan.translation_engine) is None:
        errors.append("Choose a service to translate the AI languages.")
    voice = catalog.find("voice", plan.voice_engine)
    if plan.ai_voice and voice is None:
        errors.append(
            f"AI voice isn't available for {', '.join(language_name(code) for code in plan.voice_languages)}: "
            "no voice service is set up for this event. Choose AI captions, or add a Deepgram key on API keys."
        )
    chosen_translation = catalog.find("translation", plan.translation_engine)
    if ai_languages and chosen_translation:
        unsupported = [
            language_name(code)
            for code in unsupported_languages(
                chosen_translation.provider, chosen_translation.model, (plan.spoken_language, *plan.ai_languages)
            )
        ]
        if unsupported:
            errors.append(
                f"The built-in translator doesn't support {', '.join(unsupported)}. "
                "Choose another translation service or change the AI languages."
            )
        # A new spoken language drops Mission Control's pick, so the pick only counts while it stays.
        on_floor = (floor_pick if plan.spoken_language == spoken_now else None, floor_held)
        for code in unsupported_languages(
            chosen_translation.provider,
            chosen_translation.model,
            [code for code in on_floor if code not in (plan.spoken_language, *plan.ai_languages)],
        ):
            errors.append(
                f"{language_name(code)} is spoken on the floor right now and the chosen translation service "
                f"can't translate from it. Choose another service, or switch the floor back to "
                f"{language_name(plan.spoken_language)} first."
            )
    if plan.ai_voice and voice is not None:
        supported = voice_languages_for(voice.provider)
        unsupported = [language_name(code) for code in plan.voice_languages if code not in supported]
        if unsupported:
            errors.append(
                f"AI voice isn't supported for {', '.join(unsupported)}: {voice.label} can't speak "
                f"{'it' if len(unsupported) == 1 else 'them'}. Choose AI captions so listeners can read it, "
                "or Interpreter, or another voice under AI services in the review step."
            )
    return plan, tuple(errors)


# ── Applying a plan ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class ApplyResult:
    added_booths: tuple[str, ...]
    removed_booths: tuple[str, ...]
    kept_live_booths: tuple[str, ...]
    # Booths that interpreted back into the spoken language and no longer do (#1397).
    one_way_booths: tuple[str, ...] = ()


def default_jitsi_url(event_slug: str, room_id: int, display_name: str) -> str:
    return _make_jitsi_url(settings.effective_jitsi_base_url, default_meeting_name(event_slug, room_id, display_name))


async def apply_plan(
    session: AsyncSession,
    event: Event,
    room: Room,
    plan: RoomPlan,
    catalog: EngineCatalog,
    live_booth_codes: Iterable[str] = (),
) -> ApplyResult:
    """Make the room match the plan. Booths that are live right now are never removed."""
    room.display_name = plan.display_name
    room.floor_language_code = plan.spoken_language

    live = set(live_booth_codes)
    wanted = set(plan.interpreter_languages)
    existing: list[DBBooth] = await list_booths_for_room(session, room.id)
    existing_codes = {b.language_code for b in existing}
    added = [code for code in plan.interpreter_languages if code not in existing_codes]
    removed: list[str] = []
    kept_live: list[str] = []
    for booth in existing:
        if booth.language_code in wanted:
            continue
        if booth.language_code in live:
            kept_live.append(booth.language_code)
        else:
            await delete_booth(session, booth.id)
            removed.append(booth.language_code)
    for code in added:
        await create_booth(
            session, event_id=event.id, room_id=room.id, language_code=code, language_name=language_name(code)
        )
    one_way: list[str] = []
    for booth in await list_booths_for_room(session, room.id):
        if booth.language_code in kept_live:
            # A kept booth keeps its two-way setting while it still interprets back into the spoken language.
            return_code = plan.spoken_language if booth.return_language_code == plan.spoken_language else None
        else:
            return_code = plan.spoken_language if booth.language_code in plan.two_way else None
        if booth.return_language_code and booth.return_language_code != return_code:
            one_way.append(booth.language_code)
        booth.return_language_code = return_code

    room.floor_transcription_enabled = plan.uses_speech_recognition
    if plan.uses_speech_recognition:
        speech = catalog.find("speech", plan.speech_engine)
        if speech and (speech.provider != room.floor_transcription_provider or not room.floor_transcription_model):
            room.floor_transcription_provider = speech.provider
            room.floor_transcription_model = speech.model

    ai_codes = tuple(code for code in plan.ai_languages if code not in kept_live)
    room.floor_translation_enabled = bool(ai_codes)
    if ai_codes:
        translation = catalog.find("translation", plan.translation_engine)
        # Keep a model chosen on the Captions tab while the provider stays the same, unless the
        # operator has since taken that model off the self-hosted or built-in allow list.
        if translation and (
            translation.provider != room.floor_translation_provider
            or not room.floor_translation_model
            or (
                translation.provider == "self_hosted"
                and not settings.self_hosted_llm_allows(room.floor_translation_model)
            )
            or (translation.provider == "local" and not settings.local_translation_allows(room.floor_translation_model))
        ):
            room.floor_translation_provider = translation.provider
            room.floor_translation_model = translation.model
    await _sync_translation_languages(session, room.id, ai_codes, plan.voice_languages)

    room.floor_tts_enabled = bool(ai_codes) and plan.ai_voice
    if room.floor_tts_enabled:
        voice = catalog.find("voice", plan.voice_engine)
        if voice:
            room.floor_tts_provider = voice.provider

    await session.flush()
    return ApplyResult(tuple(added), tuple(removed), tuple(kept_live), tuple(one_way))


def _nllb_language_name(code: str) -> str:
    lang = pycountry.languages.get(alpha_2=code)
    return lang.name if lang else language_name(code)


async def _sync_translation_languages(
    session: AsyncSession, room_id: int, codes: Sequence[str], voice_codes: Sequence[str]
) -> None:
    rows = await session.scalars(select(RoomTranslationLanguage).where(RoomTranslationLanguage.room_id == room_id))
    existing = {row.language_code: row for row in rows}
    wanted = set(codes)
    for code, row in existing.items():
        row.enabled = code in wanted
        row.tts_enabled = code in voice_codes
    for code in codes:
        if code not in existing:
            session.add(
                RoomTranslationLanguage(
                    room_id=room_id,
                    language_code=code,
                    language_name=_nllb_language_name(code),
                    enabled=True,
                    tts_enabled=code in voice_codes,
                )
            )


# ── Summaries for the room pages ─────────────────────────────────────────


@dataclass(frozen=True)
class LanguageLine:
    code: str
    name: str
    delivery: str
    label: str


@dataclass(frozen=True)
class RoomSummary:
    spoken_language: str | None
    captions: bool
    ai_voice: bool
    languages: tuple[LanguageLine, ...]

    @property
    def mode_label(self) -> str:
        if not self.languages and self.captions:
            return "Captions only"
        mode = room_mode([(line.code, line.delivery) for line in self.languages])
        return {
            MODE_INTERPRETERS: "Interpreters",
            MODE_AI: "AI",
            MODE_BOTH: "Interpreters and AI",
        }.get(mode, "Not set up yet")


def summarize(room: Room, snapshot: RoomSnapshot) -> RoomSummary:
    plan = snapshot.plan
    lines = tuple(
        LanguageLine(code, language_name(code), delivery, DELIVERY_LABELS.get(delivery, "Interpreter and AI"))
        for code, delivery in plan.languages
    )
    return RoomSummary(
        spoken_language=language_name(room.floor_language_code) if room.floor_language_code else None,
        captions=plan.captions,
        ai_voice=plan.ai_voice and bool(plan.ai_languages),
        languages=lines,
    )


# ── Room audio ───────────────────────────────────────────────────────────

AUDIO_YOUTUBE = "youtube"
AUDIO_MEETING = "meeting"
AUDIO_ENCODER = "encoder"
AUDIO_DESK = "desk"

# How video reaches YouTube, in the "From a YouTube stream" guide (#1087, plan 007).
YOUTUBE_ROUTE_MULTI = "multi"  # the streaming tool also sends VoxBento an RTMPS copy; YouTube is independent
YOUTUBE_ROUTE_FORWARD = "forward"  # the encoder sends to VoxBento, which forwards to YouTube
YOUTUBE_ROUTE_TAB = "tab"  # a browser tab plays the stream and the sender shares its sound


def room_audio_choice(room: Room) -> str:
    """Which way VoxBento hears the room today, so the Room audio tab opens on it ('' if none yet).

    Only saved room state counts. A room forwarding to YouTube, or hearing a YouTube-linked room through
    one of the guide's routes (an RTMPS copy or the browser sender), opens on the YouTube guide, which holds
    those same controls. A WHIP encoder has no route there, so it stays on the streaming-software card.
    """
    if room.floor_source == "program_ingest":
        route = youtube_route(room)
        if route == YOUTUBE_ROUTE_FORWARD or (route and room.youtube_broadcast_id):
            return AUDIO_YOUTUBE
    return floor_feed_choice(room) or (AUDIO_YOUTUBE if room.youtube_broadcast_id else "")


def floor_feed_choice(room: Room) -> str:
    """What feeds the room floor today: the desk, an encoder or the meeting ('' if none yet).

    Unlike ``room_audio_choice`` this never answers the YouTube guide, so the booth's floor label names
    the real feed, an encoder, for a room forwarding to YouTube.
    """
    if room.floor_source == "program_ingest":
        if room.program_session_secret_hash:
            return AUDIO_DESK
        if room.program_key_hash:
            return AUDIO_ENCODER
    if room.meeting_agent_enabled:
        return AUDIO_MEETING
    return ""


def youtube_route(room: Room) -> str:
    """The YouTube guide's route that matches the room's saved source ('' until one is set up)."""
    if room.floor_source != "program_ingest":
        return ""
    if room.program_ingest_mode == RELAY_MODE:
        return YOUTUBE_ROUTE_FORWARD
    if room.program_key_hash and room.program_ingest_mode == RTMPS_MODE:
        return YOUTUBE_ROUTE_MULTI
    # Starting the sender switches the room to WHIP and keeps an earlier WHIP token, so a session counts
    # whether or not one is there.
    if room.program_session_secret_hash and room.program_ingest_mode == WHIP_MODE:
        return YOUTUBE_ROUTE_TAB
    return ""
