"""SQLAlchemy declarative models for persistent portal entities.

Six tables:
- ``events`` — top-level event container (slug is unique key)
- ``rooms`` — rooms within an event (mapped to Eventyay rooms)
- ``booths`` — interpretation booths (one per language per room)
- ``invite_tokens`` — single-use invite tokens for booth access
- ``users`` — registered user accounts
- ``event_memberships`` — per-event role assignments for users
- ``booth_memberships`` — per-booth role assignments for users (e.g. interpreter)

Design decisions
~~~~~~~~~~~~~~~~
- **No mediamtx_path column**: derived at runtime via
  ``portal.booth_identity.make_mediamtx_path(event.slug, booth.language_code)``.
- **No hls_url column**: WHEP is the primary playback protocol.
- **Model name DBBooth**: avoids collision with the in-memory ``Booth``
  dataclass in ``portal.booth_state``.
- **InviteToken.role** stores a booth role validated against
  ``portal.roles.BOOTH_ROLES`` (invitations are always to a booth).
"""

from __future__ import annotations

import secrets
from datetime import date, datetime, timezone
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, validates

from portal.booth_identity import make_mediamtx_path, validate_booth_language_code, validate_event_slug
from portal.roles import assignment_error

TOKEN_LENGTH = 64  # hex characters → 32 bytes of entropy


def utc_now() -> datetime:
    return datetime.now(tz=timezone.utc)


def generate_token() -> str:
    return secrets.token_hex(TOKEN_LENGTH // 2)


def generate_public_id() -> str:
    return secrets.token_urlsafe(12)


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Event
# ---------------------------------------------------------------------------


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(200))
    transcription_api_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    encrypted_openai_api_key: Mapped[str | None] = mapped_column("openai_api_key", Text, nullable=True, default=None)
    encrypted_deepgram_api_key: Mapped[str | None] = mapped_column(
        "deepgram_api_key", Text, nullable=True, default=None
    )
    encrypted_nvidia_api_key: Mapped[str | None] = mapped_column("nvidia_api_key", Text, nullable=True, default=None)
    encrypted_elevenlabs_api_key: Mapped[str | None] = mapped_column(
        "elevenlabs_api_key", Text, nullable=True, default=None
    )
    encrypted_atlascloud_api_key: Mapped[str | None] = mapped_column(
        "atlascloud_api_key", Text, nullable=True, default=None
    )
    encrypted_translation_openai_api_key: Mapped[str | None] = mapped_column(
        "translation_openai_api_key", Text, nullable=True, default=None
    )
    encrypted_openrouter_api_key: Mapped[str | None] = mapped_column(
        "openrouter_api_key", Text, nullable=True, default=None
    )
    encrypted_gemini_api_key: Mapped[str | None] = mapped_column("gemini_api_key", Text, nullable=True, default=None)
    encrypted_anthropic_api_key: Mapped[str | None] = mapped_column(
        "anthropic_api_key", Text, nullable=True, default=None
    )
    encrypted_groq_api_key: Mapped[str | None] = mapped_column("groq_api_key", Text, nullable=True, default=None)
    listener_join_code: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    meeting_analysis_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    meeting_analysis_provider: Mapped[str] = mapped_column(String(50), default="local", server_default="local")
    meeting_analysis_model: Mapped[str] = mapped_column(String(100), default="", server_default="")
    # Write a report on its own when a channel's captions stop (#1080 phase 2).
    meeting_analysis_auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)

    rooms: Mapped[list[Room]] = relationship(back_populates="event", cascade="all, delete-orphan")
    booths: Mapped[list[DBBooth]] = relationship(back_populates="event", cascade="all, delete-orphan")
    api_keys: Mapped[list[EventAPIKey]] = relationship(back_populates="event", cascade="all, delete-orphan")
    usage_metrics: Mapped[list[UsageMetric]] = relationship(back_populates="event", cascade="all, delete-orphan")
    ai_vocabulary_entries: Mapped[list["AIVocabularyEntry"]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )

    @validates("slug")
    def _validate_slug(self, _key: str, value: str) -> str:
        return validate_event_slug(value)

    def __repr__(self) -> str:
        return f"<Event slug={self.slug!r}>"


# ---------------------------------------------------------------------------
# Room
# ---------------------------------------------------------------------------


class Room(Base):
    __tablename__ = "rooms"
    __table_args__ = (Index("uq_room_event_eventyay_id", "event_id", "eventyay_room_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    display_name: Mapped[str] = mapped_column(String(200))
    eventyay_room_id: Mapped[str | None] = mapped_column(String(200), nullable=True, default=None)
    jitsi_url: Mapped[str | None] = mapped_column(String(500), nullable=True, default=None)
    monitor_floor_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true())
    monitor_meeting_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true())
    relay_booth_id: Mapped[int | None] = mapped_column(
        ForeignKey("booths.id", ondelete="SET NULL"), nullable=True, default=None
    )
    floor_transcription_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    floor_transcription_provider: Mapped[str] = mapped_column(
        String(20), default="local", server_default=sa.text("'local'")
    )
    floor_transcription_model: Mapped[str] = mapped_column(String(40), default="tiny", server_default=sa.text("'tiny'"))
    floor_language_code: Mapped[str | None] = mapped_column(String(10), nullable=True, default=None)
    floor_source: Mapped[str] = mapped_column(String(20), default="jitsi_bot", server_default="jitsi_bot")
    meeting_agent_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    program_key_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    program_key_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Short-lived credential for the first-party browser sender, kept separate from the encoder key.
    program_session_secret_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    program_session_secret_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    program_session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    program_connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    program_disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    program_sync_offset_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # "whip" and "rtmps" (#1087) keep YouTube independent (VoxBento is an extra destination over WHIP
    # or RTMPS); "rtmps_relay" puts VoxBento in the YouTube path (#749).
    program_ingest_mode: Mapped[str] = mapped_column(String(20), default="whip", server_default="whip")
    program_relay_server: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Fernet-encrypted YouTube stream key; write-only from the API, never returned or logged.
    program_relay_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    program_relay_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The YouTube broadcast this room streams to, and the stream bound to it in YouTube Studio.
    youtube_broadcast_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    youtube_stream_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Which captions go to the broadcast's CC track (plan 006): None = off, "floor" = the spoken language,
    # otherwise one of the room's translation language codes.
    youtube_captions_language: Mapped[str | None] = mapped_column(String(20), nullable=True)
    floor_caption_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # Translation Settings
    floor_translation_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    floor_translation_provider: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    floor_translation_model: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    floor_source_language_code: Mapped[str] = mapped_column(String(20), default="en", server_default=sa.text("'en'"))
    floor_ai_interpreter_persona: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    floor_ai_interpretation_style: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    floor_ai_vocabulary_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")

    # TTS Settings
    floor_tts_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    floor_tts_provider: Mapped[str] = mapped_column(
        String(20), default="deepgram", server_default=sa.text("'deepgram'")
    )
    floor_tts_voice: Mapped[str] = mapped_column(String(50), default="M1", server_default=sa.text("'M1'"))
    audio_delay_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    event: Mapped[Event] = relationship(back_populates="rooms")
    booths: Mapped[list["DBBooth"]] = relationship(
        back_populates="room", cascade="all, delete-orphan", foreign_keys="DBBooth.room_id"
    )
    relay_booth: Mapped["DBBooth"] = relationship("DBBooth", foreign_keys=[relay_booth_id])
    translation_languages: Mapped[list["RoomTranslationLanguage"]] = relationship(
        back_populates="room", cascade="all, delete-orphan"
    )
    ai_vocabulary_entries: Mapped[list["AIVocabularyEntry"]] = relationship(
        back_populates="room", cascade="all, delete-orphan"
    )

    @property
    def has_floor_captions(self) -> bool:
        """Floor transcription is on and has a real provider, so the floor has a caption channel."""
        provider = (self.floor_transcription_provider or "").strip().lower()
        return bool(self.floor_transcription_enabled) and provider not in {"", "none"}

    def __repr__(self) -> str:
        return f"<Room id={self.id} name={self.display_name!r}>"


# ---------------------------------------------------------------------------
# DBBooth
# ---------------------------------------------------------------------------


class DBBooth(Base):
    """Persistent booth record — one per language per room.

    ``mediamtx_path`` is a runtime-derived property, NOT a stored column.
    """

    __tablename__ = "booths"
    __table_args__ = (
        Index("ix_booths_room_language", "room_id", "language_code", unique=True),
        Index("ix_booths_event_id", "event_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False)
    language_code: Mapped[str] = mapped_column(String(2))
    language_name: Mapped[str] = mapped_column(String(100))
    transcription_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    transcription_provider: Mapped[str] = mapped_column(String(20), default="local", server_default=sa.text("'local'"))
    transcription_model: Mapped[str] = mapped_column(String(40), default="tiny", server_default=sa.text("'tiny'"))

    # Broadcast Lock
    broadcast_unlocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Translation Settings
    translation_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    translation_provider: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    translation_model: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    # Last caption sequence published for this booth; survives handovers, reconnects and restarts (#1365).
    caption_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    event: Mapped[Event] = relationship(back_populates="booths")
    room: Mapped[Room] = relationship(back_populates="booths", foreign_keys=[room_id])
    translation_languages: Mapped[list["BoothTranslationLanguage"]] = relationship(
        back_populates="booth", cascade="all, delete-orphan"
    )
    ai_vocabulary_entries: Mapped[list["AIVocabularyEntry"]] = relationship(
        back_populates="booth", cascade="all, delete-orphan"
    )
    invite_tokens: Mapped[list[InviteToken]] = relationship(
        back_populates="booth",
        cascade="all, delete-orphan",
    )
    memberships: Mapped[list[BoothMembership]] = relationship(
        back_populates="booth",
        cascade="all, delete-orphan",
    )

    @validates("language_code")
    def _validate_language_code(self, _key: str, value: str) -> str:
        # Every write to a booth goes through here, including the legacy API and
        # the admin helpers, so the reserved floor marker is rejected once.
        return validate_booth_language_code(value)

    @validates("transcription_provider")
    def _validate_transcription_provider(self, _key: str, value: str) -> str:
        # Avoid circular imports since models are imported everywhere
        from portal.transcription.providers.base import ProviderEnum

        try:
            ProviderEnum(value)
        except ValueError:
            raise ValueError(
                f"Invalid transcription provider '{value}'. Must be one of: {[p.value for p in ProviderEnum]}"
            )
        return value

    @property
    def mediamtx_path(self) -> str:
        """Derive MediaMTX stream path from event slug + language code.

        Requires that ``self.event`` is loaded (use ``select_related`` /
        ``joinedload``).
        """
        return make_mediamtx_path(self.event.slug, self.room_id, self.language_code)

    def __repr__(self) -> str:
        return f"<DBBooth id={self.id} lang={self.language_code!r}>"


# ---------------------------------------------------------------------------
# TranscriptSegment
# ---------------------------------------------------------------------------


class TranscriptSegment(Base):
    __tablename__ = "transcript_segments"
    # The export filters on room + language and orders by (created_at, id). booth_id is cleared,
    # not cascaded, when the booth is removed, so its transcript stays readable (#1364).
    __table_args__ = (
        Index("ix_transcript_segments_room_language_created", "room_id", "language_code", "created_at", "id"),
        Index("ix_transcript_segments_booth_id", "booth_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    row_key: Mapped[str] = mapped_column(
        String(32),
        default=lambda: uuid4().hex,
        unique=True,
        index=True,
    )
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"))
    booth_id: Mapped[int | None] = mapped_column(
        ForeignKey("booths.id", ondelete="SET NULL"), nullable=True, default=None
    )
    language_code: Mapped[str] = mapped_column(String(10))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class TranscriptExportSnapshot(Base):
    __tablename__ = "transcript_export_snapshots"
    __table_args__ = (
        Index("ix_transcript_export_snapshots_event_id", "event_id"),
        Index("ix_transcript_export_snapshots_room_id", "room_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"))
    language_code: Mapped[str] = mapped_column(String(10))
    target_lang: Mapped[str | None] = mapped_column(String(20), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class TranscriptExportSnapshotItem(Base):
    __tablename__ = "transcript_export_snapshot_items"

    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("transcript_export_snapshots.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(primary_key=True)
    segment_id: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------------------
# RoomTranslationLanguage
# ---------------------------------------------------------------------------


class RoomTranslationLanguage(Base):
    __tablename__ = "room_translation_languages"
    __table_args__ = (Index("ix_translation_room_language", "room_id", "language_code", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"))
    language_code: Mapped[str] = mapped_column(String(20))
    language_name: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    # False for AI text languages: translated for reading, never spoken.
    tts_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")

    room: Mapped[Room] = relationship(back_populates="translation_languages")


# ---------------------------------------------------------------------------
# BoothTranslationLanguage
# ---------------------------------------------------------------------------


class BoothTranslationLanguage(Base):
    __tablename__ = "booth_translation_languages"
    __table_args__ = (Index("ix_translation_booth_language", "booth_id", "language_code", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    booth_id: Mapped[int] = mapped_column(ForeignKey("booths.id", ondelete="CASCADE"))
    language_code: Mapped[str] = mapped_column(String(20))
    language_name: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")

    booth: Mapped["DBBooth"] = relationship(back_populates="translation_languages")


# ---------------------------------------------------------------------------
# AI interpretation vocabulary
# ---------------------------------------------------------------------------


class AIVocabularyEntry(Base):
    __tablename__ = "ai_vocabulary_entries"
    __table_args__ = (
        Index("ix_ai_vocab_event_language", "event_id", "target_language"),
        Index("ix_ai_vocab_room_language", "room_id", "target_language"),
        Index("ix_ai_vocab_booth_language", "booth_id", "target_language"),
        Index("ix_ai_vocab_source_term", "source_term"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    room_id: Mapped[int | None] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), nullable=True, default=None)
    booth_id: Mapped[int | None] = mapped_column(
        ForeignKey("booths.id", ondelete="CASCADE"), nullable=True, default=None
    )
    source_term: Mapped[str] = mapped_column(String(255))
    target_language: Mapped[str] = mapped_column(String(20), default="all", server_default="all")
    target_term: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    case_sensitive: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    match_type: Mapped[str] = mapped_column(String(20), default="phrase", server_default="phrase")
    priority: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    event: Mapped[Event] = relationship(back_populates="ai_vocabulary_entries")
    room: Mapped[Room | None] = relationship(back_populates="ai_vocabulary_entries")
    booth: Mapped[DBBooth | None] = relationship(back_populates="ai_vocabulary_entries")


# ---------------------------------------------------------------------------
# TranscriptTranslation
# ---------------------------------------------------------------------------


class TranscriptTranslation(Base):
    __tablename__ = "transcript_translations"
    __table_args__ = (Index("ix_translation_segment_language", "segment_id", "language_code", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    row_key: Mapped[str] = mapped_column(
        String(32),
        default=lambda: uuid4().hex,
        unique=True,
        index=True,
    )
    segment_id: Mapped[int] = mapped_column(ForeignKey("transcript_segments.id", ondelete="CASCADE"))
    language_code: Mapped[str] = mapped_column(String(20))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


# ---------------------------------------------------------------------------
# InviteToken
# ---------------------------------------------------------------------------


class InviteToken(Base):
    __tablename__ = "invite_tokens"

    token: Mapped[str] = mapped_column(String(TOKEN_LENGTH), primary_key=True, default=generate_token)
    public_id: Mapped[str] = mapped_column(
        String(32), unique=True, index=True, nullable=False, default=generate_public_id
    )
    booth_id: Mapped[int] = mapped_column(ForeignKey("booths.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(20))
    label: Mapped[str] = mapped_column(String(200), default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    booth: Mapped[DBBooth] = relationship(back_populates="invite_tokens")

    @validates("role")
    def _validate_role(self, _key: str, value: str) -> str:
        if error := assignment_error(value, "booth"):
            raise ValueError(error)
        return value

    @property
    def is_expired(self) -> bool:
        if self.expires_at is None:
            return False
        now = utc_now()
        exp = self.expires_at
        # SQLite strips timezone info; normalise both to UTC-aware
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return now >= exp

    @property
    def is_used(self) -> bool:
        return self.used_at is not None

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    def __repr__(self) -> str:
        return f"<InviteToken token={self.token[:8]}… role={self.role!r}>"


# ---------------------------------------------------------------------------
# AuthToken
# ---------------------------------------------------------------------------


TOKEN_TYPE_VERIFICATION = "verification"  # nosec B105
TOKEN_TYPE_MAGIC_LINK = "magic_link"  # nosec B105
TOKEN_TYPE_PASSWORD_RESET = "password_reset"  # nosec B105
TOKEN_TYPE_HOSTING_INVITE = "hosting_invite"  # nosec B105


class AuthToken(Base):
    __tablename__ = "auth_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    jti: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token_type: Mapped[str] = mapped_column(String(20))  # 'verification', 'magic_link', 'password_reset'
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    user: Mapped["User"] = relationship()

    @property
    def is_expired(self) -> bool:
        now = utc_now()
        exp = self.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return now >= exp

    @property
    def is_used(self) -> bool:
        return self.used_at is not None

    def __repr__(self) -> str:
        return f"<AuthToken user_id={self.user_id} type={self.token_type!r}>"


# ---------------------------------------------------------------------------
# User
# ---------------------------------------------------------------------------


class User(Base):
    """Registered user account.

    Users sign up with email + password. They have no global booth role —
    roles are assigned per-event via ``EventMembership``.  The only
    system-level flag is ``is_admin`` which grants admin panel access.
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str | None] = mapped_column(String(200), nullable=True, default=None)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    can_host: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    hosting_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    hosting_revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    sessions_valid_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    last_sign_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    memberships: Mapped[list[EventMembership]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    room_memberships: Mapped[list["RoomMembership"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    booth_memberships: Mapped[list[BoothMembership]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    hosting_requests: Mapped[list["HostingRequest"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        foreign_keys="HostingRequest.user_id",
    )

    @validates("email")
    def _validate_email(self, _key: str, value: str) -> str:
        value = value.strip().lower()
        if "@" not in value or "." not in value.split("@")[-1]:
            raise ValueError("Invalid email address.")
        return value

    def __repr__(self) -> str:
        return f"<User id={self.id} email={self.email!r}>"


# ---------------------------------------------------------------------------
# HostingRequest
# ---------------------------------------------------------------------------

HOSTING_REQUEST_OPEN = "open"
HOSTING_REQUEST_GRANTED = "granted"
HOSTING_REQUEST_DECLINED = "declined"


class HostingRequest(Base):
    """A signed-in user's request for hosting access, reviewed by an Admin.

    A user has at most one open request; granted and declined requests are
    kept for the record but no longer listed.
    """

    __tablename__ = "hosting_requests"
    __table_args__ = (
        Index(
            "uq_hosting_requests_open_user",
            "user_id",
            unique=True,
            sqlite_where=sa.text("status = 'open'"),
            postgresql_where=sa.text("status = 'open'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    organization: Mapped[str] = mapped_column(String(200))
    event_name: Mapped[str] = mapped_column(String(200))
    event_starts_on: Mapped[date | None] = mapped_column(Date, nullable=True, default=None)
    event_ends_on: Mapped[date | None] = mapped_column(Date, nullable=True, default=None)
    languages: Mapped[str] = mapped_column(String(500))
    message: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default=HOSTING_REQUEST_OPEN, index=True)
    decline_reason: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    decided_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    user: Mapped[User] = relationship(back_populates="hosting_requests", foreign_keys=[user_id])

    def __repr__(self) -> str:
        return f"<HostingRequest id={self.id} user_id={self.user_id} status={self.status!r}>"


# ---------------------------------------------------------------------------
# EventMembership
# ---------------------------------------------------------------------------

# Which roles can be given at each level is defined in portal.roles (#757).


class EventMembership(Base):
    """Per-event role assignment for a user.

    A user can have different roles in different events. For example,
    a user might be an interpreter for PyCon and a coordinator for FOSDEM.
    """

    __tablename__ = "event_memberships"
    __table_args__ = (Index("ix_membership_user_event", "user_id", "event_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    user: Mapped[User] = relationship(back_populates="memberships")
    event: Mapped[Event] = relationship()

    @validates("role")
    def _validate_role(self, _key: str, value: str) -> str:
        if error := assignment_error(value, "event"):
            raise ValueError(error)
        return value

    def __repr__(self) -> str:
        return f"<EventMembership user={self.user_id} event={self.event_id} role={self.role!r}>"


# ---------------------------------------------------------------------------
# BoothMembership
# ---------------------------------------------------------------------------


class BoothMembership(Base):
    """Per-booth role assignment for a user.

    Used to assign specific interpreters/listeners to specific booths.
    """

    __tablename__ = "booth_memberships"
    __table_args__ = (Index("ix_membership_user_booth", "user_id", "booth_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    booth_id: Mapped[int] = mapped_column(ForeignKey("booths.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    user: Mapped[User] = relationship(back_populates="booth_memberships")
    booth: Mapped[DBBooth] = relationship(back_populates="memberships")

    @validates("role")
    def _validate_role(self, _key: str, value: str) -> str:
        if error := assignment_error(value, "booth"):
            raise ValueError(error)
        return value

    def __repr__(self) -> str:
        return f"<BoothMembership user={self.user_id} booth={self.booth_id} role={self.role!r}>"


# ---------------------------------------------------------------------------
# RoomMembership
# ---------------------------------------------------------------------------


class RoomMembership(Base):
    """Per-room role assignment for a user.

    Used to assign specific coordinators to specific rooms.
    """

    __tablename__ = "room_memberships"
    __table_args__ = (Index("ix_membership_user_room", "user_id", "room_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    user: Mapped[User] = relationship(back_populates="room_memberships")
    room: Mapped[Room] = relationship()

    @validates("role")
    def _validate_role(self, _key: str, value: str) -> str:
        if error := assignment_error(value, "room"):
            raise ValueError(error)
        return value

    def __repr__(self) -> str:
        return f"<RoomMembership user={self.user_id} room={self.room_id} role={self.role!r}>"


# ---------------------------------------------------------------------------
# API Keys & Metrics (Embeddable B2B)
# ---------------------------------------------------------------------------


class EventAPIKey(Base):
    __tablename__ = "event_api_keys"

    __table_args__ = (
        Index(
            "ix_event_api_keys_active_name",
            "event_id",
            "name",
            unique=True,
            postgresql_where=sa.text("active"),
            sqlite_where=sa.text("active"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    name: Mapped[str | None] = mapped_column(String(200), nullable=True, default=None)
    preview: Mapped[str] = mapped_column(String(16))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    event: Mapped[Event] = relationship(back_populates="api_keys")

    def __repr__(self) -> str:
        return f"<EventAPIKey id={self.id} event={self.event_id} preview={self.preview!r}>"


class YouTubeConnection(Base):
    """One YouTube channel authorised per event. The refresh token is Fernet-encrypted and write-only."""

    __tablename__ = "youtube_connections"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), unique=True, index=True)
    channel_id: Mapped[str] = mapped_column(String(64))
    channel_title: Mapped[str] = mapped_column(String(200))
    refresh_token_enc: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(String(500))
    connected_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # When the owner last signed in; updated_at also moves when last_error changes.
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    def __repr__(self) -> str:
        return f"<YouTubeConnection id={self.id} event={self.event_id} channel={self.channel_id!r}>"


class UsageMetric(Base):
    __tablename__ = "usage_metrics"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    metric_name: Mapped[str] = mapped_column(String(100), index=True)
    value: Mapped[int] = mapped_column(Integer, default=1)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    event: Mapped[Event] = relationship(back_populates="usage_metrics")

    def __repr__(self) -> str:
        return f"<UsageMetric event={self.event_id} metric={self.metric_name!r} value={self.value}>"


class UsageRecord(Base):
    """How much of one service an event used in one hour (#1166).

    Written in batches by ``portal.usage`` (never on the live path): each save adds to the
    row for its hour, room, service, provider, model and language. ``quantity`` is in
    ``unit`` (seconds, characters or connections), so rows of one service add up.
    """

    __tablename__ = "usage_records"
    __table_args__ = (
        Index(
            "uq_usage_records_bucket",
            "event_id",
            "period_start",
            "room_id",
            "service",
            "provider",
            "model",
            "language_code",
            unique=True,
        ),
        # The index above never matches two NULL room ids, so usage without a room gets its own.
        Index(
            "uq_usage_records_bucket_no_room",
            "event_id",
            "period_start",
            "service",
            "provider",
            "model",
            "language_code",
            unique=True,
            sqlite_where=sa.text("room_id IS NULL"),
            postgresql_where=sa.text("room_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    # A plain value, not a foreign key: usage stays after a room is removed.
    room_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    service: Mapped[str] = mapped_column(String(20))
    provider: Mapped[str] = mapped_column(String(32), default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    language_code: Mapped[str] = mapped_column(String(10), default="")
    unit: Mapped[str] = mapped_column(String(16))
    quantity: Mapped[float] = mapped_column(sa.Float, default=0.0)
    # Start of the UTC hour the usage happened in.
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    def __repr__(self) -> str:
        return f"<UsageRecord event={self.event_id} service={self.service!r} quantity={self.quantity}>"


# ---------------------------------------------------------------------------
# Interpreter attendance (#1215)
# ---------------------------------------------------------------------------


class InterpreterAttendance(Base):
    """One visit to an interpreter booth: from joining the booth page to leaving it.

    Written in batches by ``portal.attendance`` (never on the live path). ``left_at`` is
    unset while the visit is open; ``last_seen_at`` is the last time the portal saved it,
    so a visit cut short by a restart is closed there. ``interpreting_seconds`` counts the
    time the person was the active interpreter with the stream connected and the
    microphone on.
    """

    __tablename__ = "interpreter_attendance"
    __table_args__ = (Index("ix_interpreter_attendance_event_joined", "event_id", "joined_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    # Plain values, not foreign keys: the record stays after a room or booth is removed.
    room_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    language_code: Mapped[str] = mapped_column(String(10), default="")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    # Public id of the invite link used to join, for people without an account.
    invite_public_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    role: Mapped[str] = mapped_column(String(32), default="")
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    left_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    interpreting_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    def __repr__(self) -> str:
        return f"<InterpreterAttendance id={self.id} event={self.event_id} user={self.user_id}>"


class BoothLiveState(Base):
    """What a live booth needs to survive a portal restart (TD-03).

    One row per booth with something live: Mission Control's Go Live switch and
    who held the active slot. ``portal.booth_recovery`` keeps it in step with the
    in-memory ``BoothRegistry`` and restores it at startup. ``booth_id`` is the
    registry's key, not a foreign key, so a row never blocks deleting a booth.
    """

    __tablename__ = "booth_live_state"

    booth_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    language: Mapped[str] = mapped_column(String(100), default="")
    channel_id: Mapped[str] = mapped_column(String(200), default="")
    room_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    broadcast_unlocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    active_participant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # portal.auth.booth_session_key of the active interpreter: only that session may reclaim the slot.
    active_session_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    active_display_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    active_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    active_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active_invite_public_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    active_mic_active: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    active_ingest_connected: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    def __repr__(self) -> str:
        return f"<BoothLiveState booth={self.booth_id} unlocked={self.broadcast_unlocked}>"


# ---------------------------------------------------------------------------
# OAuth2 & Developer Platform
# ---------------------------------------------------------------------------


class DeveloperAccount(Base):
    __tablename__ = "developer_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending, approved, suspended, rejected
    organization_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    user: Mapped[User] = relationship(foreign_keys=[user_id])
    reviewer: Mapped[User | None] = relationship(foreign_keys=[reviewed_by])
    clients: Mapped[list["OAuthClient"]] = relationship(
        back_populates="developer_account", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<DeveloperAccount id={self.id} user={self.user_id} status={self.status!r}>"


class OAuthClient(Base):
    __tablename__ = "oauth_clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    developer_account_id: Mapped[int] = mapped_column(ForeignKey("developer_accounts.id", ondelete="CASCADE"))
    client_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_secret_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)  # SHA-256
    name: Mapped[str] = mapped_column(String(200))
    redirect_uris: Mapped[list[str]] = mapped_column(sa.JSON, default=list)
    scopes_requested: Mapped[list[str]] = mapped_column(sa.JSON, default=list)
    is_confidential: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active, suspended, revoked
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    developer_account: Mapped[DeveloperAccount] = relationship(back_populates="clients")

    def __repr__(self) -> str:
        return f"<OAuthClient id={self.client_id} name={self.name!r} status={self.status!r}>"


class OAuthAuthorizationCode(Base):
    __tablename__ = "oauth_authorization_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("oauth_clients.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    scopes: Mapped[list[str]] = mapped_column(sa.JSON, default=list)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    code_challenge: Mapped[str] = mapped_column(String(128))
    code_challenge_method: Mapped[str] = mapped_column(String(20))
    redirect_uri: Mapped[str] = mapped_column(String(500))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    client: Mapped[OAuthClient] = relationship()
    user: Mapped[User] = relationship()
    event: Mapped[Event] = relationship()

    def __repr__(self) -> str:
        """Return string representation of OAuthAuthorizationCode."""
        return f"<OAuthAuthorizationCode id={self.id} client_id={self.client_id}>"

    @property
    def is_expired(self) -> bool:
        """Check if authorization code is expired, safely normalizing naive datetimes."""
        now = utc_now()
        exp = self.expires_at
        # SQLite strips timezone info; normalise to UTC-aware
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return now >= exp


class OAuthToken(Base):
    __tablename__ = "oauth_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("oauth_clients.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    scopes: Mapped[list[str]] = mapped_column(sa.JSON, default=list)
    access_token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    refresh_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True, nullable=True)
    parent_token_id: Mapped[int | None] = mapped_column(
        ForeignKey("oauth_tokens.id", ondelete="SET NULL"), nullable=True
    )
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    client: Mapped[OAuthClient] = relationship()
    user: Mapped[User] = relationship()
    event: Mapped[Event] = relationship()

    def __repr__(self) -> str:
        """Return string representation of OAuthToken."""
        return f"<OAuthToken id={self.id} client_id={self.client_id} revoked={self.revoked}>"

    @property
    def is_expired(self) -> bool:
        """Check if OAuth token is expired, safely normalizing naive datetimes."""
        now = utc_now()
        exp = self.expires_at
        # SQLite strips timezone info; normalise to UTC-aware
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return now >= exp


class OAuthConsentGrant(Base):
    __tablename__ = "oauth_consent_grants"
    __table_args__ = (Index("ix_oauth_consent_client_user_event", "client_id", "user_id", "event_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("oauth_clients.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    scopes: Mapped[list[str]] = mapped_column(sa.JSON, default=list)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    client: Mapped[OAuthClient] = relationship()
    user: Mapped[User] = relationship()
    event: Mapped[Event] = relationship()

    def __repr__(self) -> str:
        return f"<OAuthConsentGrant id={self.id} client_id={self.client_id} user_id={self.user_id}>"


class OAuthAuditLog(Base):
    __tablename__ = "oauth_audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_id: Mapped[int | None] = mapped_column(ForeignKey("oauth_tokens.id", ondelete="SET NULL"), nullable=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("oauth_clients.id", ondelete="SET NULL"), nullable=True)
    event_id: Mapped[int | None] = mapped_column(ForeignKey("events.id", ondelete="SET NULL"), nullable=True)
    action: Mapped[str] = mapped_column(String(100))
    request_path: Mapped[str] = mapped_column(String(500))
    status_code: Mapped[int] = mapped_column(Integer)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    def __repr__(self) -> str:
        return f"<OAuthAuditLog id={self.id} action={self.action!r} status={self.status_code}>"


class WebhookSubscription(Base):
    __tablename__ = "webhook_subscriptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    developer_account_id: Mapped[int] = mapped_column(ForeignKey("developer_accounts.id", ondelete="CASCADE"))
    target_url: Mapped[str] = mapped_column(String(2000))
    event_types: Mapped[list[str]] = mapped_column(sa.JSON, default=list)
    secret_key: Mapped[str] = mapped_column(String(64))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    developer_account: Mapped[DeveloperAccount] = relationship()

    def __repr__(self) -> str:
        return f"<WebhookSubscription id={self.id} target_url={self.target_url!r} is_active={self.is_active}>"


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"

    id: Mapped[int] = mapped_column(primary_key=True)
    subscription_id: Mapped[int] = mapped_column(ForeignKey("webhook_subscriptions.id", ondelete="CASCADE"))
    event_type: Mapped[str] = mapped_column(String(100))
    payload: Mapped[dict] = mapped_column(sa.JSON, default=dict)
    payload_version: Mapped[str] = mapped_column(String(20), default="1")
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending, delivering, succeeded, failed, dead
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_error: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    subscription: Mapped[WebhookSubscription] = relationship()

    def __repr__(self) -> str:
        return f"<WebhookDelivery id={self.id} status={self.status!r} attempt={self.attempt_count}>"


# ---------------------------------------------------------------------------
# Email notification outbox
# ---------------------------------------------------------------------------


class EmailTemplate(Base):
    """The editable, published version of a named transactional email."""

    __tablename__ = "email_templates"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    draft_subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    draft_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class EmailTemplateRevision(Base):
    """Immutable audit trail for each published template version."""

    __tablename__ = "email_template_revisions"
    __table_args__ = (UniqueConstraint("template_key", "version", name="uq_email_template_revision"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    template_key: Mapped[str] = mapped_column(ForeignKey("email_templates.key", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    subject: Mapped[str] = mapped_column(Text)
    html: Mapped[str] = mapped_column(Text)
    published_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class EmailSettings(Base):
    """Branding shared by every email (one row, id 1). No row means the defaults."""

    __tablename__ = "email_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    show_logo: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true())
    # An https image URL; empty means the VoxBento logo served by this site.
    logo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class LiveDemoSettings(Base):
    """Admin settings for the home-page live demo (one row, id 1). No row means the server defaults.

    The ``LIVE_DEMO_*`` environment variables supply those defaults, and ``LIVE_DEMO_ENABLED=false``
    switches the demo off whatever is saved here.
    """

    __tablename__ = "live_demo_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true())
    voice_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true())
    whisper_model: Mapped[str] = mapped_column(String(20), default="base", server_default="base")
    max_sessions: Mapped[int] = mapped_column(Integer, default=2, server_default="2")
    max_session_seconds: Mapped[int] = mapped_column(Integer, default=120, server_default="120")
    sessions_per_ip_per_hour: Mapped[int] = mapped_column(Integer, default=12, server_default="12")
    max_targets: Mapped[int] = mapped_column(Integer, default=3, server_default="3")
    # One entry per line: "term", "term = translation" or "term = fr: translation".
    glossary: Mapped[str] = mapped_column(Text, default="", server_default="")
    ai_source: Mapped[str] = mapped_column(String(20), default="built_in", server_default="built_in")
    speech_choice: Mapped[str] = mapped_column(Text, default="local|base", server_default="local|base")
    translation_choice: Mapped[str] = mapped_column(
        Text, default="local|nllb-200-distilled-600M", server_default="local|nllb-200-distilled-600M"
    )
    voice_provider: Mapped[str] = mapped_column(Text, default="supertonic", server_default="supertonic")
    voice: Mapped[str] = mapped_column(Text, default="", server_default="")
    persona: Mapped[str] = mapped_column(Text, default="", server_default="")
    style: Mapped[str] = mapped_column(Text, default="", server_default="")
    encrypted_speech_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    encrypted_translation_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    encrypted_voice_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Visitor audio the demo accepts per UTC day, in minutes; caps hosted-service spend.
    daily_minutes: Mapped[int] = mapped_column(Integer, default=120, server_default="120")
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class EmailDelivery(Base):
    """An encrypted rendered message awaiting SMTP delivery or its audit record."""

    __tablename__ = "email_deliveries"
    __table_args__ = (
        Index("ix_email_deliveries_due", "status", "scheduled_at"),
        Index("ix_email_deliveries_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    notification_key: Mapped[str] = mapped_column(String(80), index=True)
    recipient: Mapped[str] = mapped_column(String(320))
    encrypted_subject: Mapped[str] = mapped_column(Text)
    encrypted_html: Mapped[str] = mapped_column(Text)
    template_version: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The sign-in or invitation token this email links to. Deliberately not a foreign key:
    # once the token is deleted the id must stay, so the outbox finds no token and drops the email.
    auth_token_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class MeetingReport(Base):
    __tablename__ = "meeting_reports"
    __table_args__ = (
        Index("ix_meeting_reports_room_created", "room_id", "created_at"),
        Index(
            "uq_meeting_reports_room_in_progress",
            "room_id",
            unique=True,
            sqlite_where=sa.text("status IN ('pending', 'running')"),
            postgresql_where=sa.text("status IN ('pending', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"))
    channel_id: Mapped[str] = mapped_column(String(100))
    channel_label: Mapped[str] = mapped_column(String(200))
    language_code: Mapped[str] = mapped_column(String(20))
    provider: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    error: Mapped[str | None] = mapped_column(String(500), nullable=True, default=None)
    title: Mapped[str] = mapped_column(String(200), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    sections_json: Mapped[str] = mapped_column(Text, default="[]")
    last_segment_id: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    session_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    session_ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    covered_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    segment_count: Mapped[int] = mapped_column(Integer, default=0)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    tokens_used: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # The translation language read instead of the spoken transcript; None for the transcript itself.
    transcript_language: Mapped[str | None] = mapped_column(String(20), nullable=True, default=None)
    # Written when the channel's captions stopped, rather than asked for.
    automatic: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    transcript_row_ids: Mapped[list[str] | list[int] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True, default=None
    )
