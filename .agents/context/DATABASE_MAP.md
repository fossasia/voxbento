# VoxBento — Database Map

> Derived from `portal/models.py`, `portal/database.py`, and `alembic/versions/`.
> Engine: SQLAlchemy 2.0 async. Dev: SQLite (`aiosqlite`). Prod: PostgreSQL (`asyncpg`).

---

## Table Overview

```
events (1)
  └── rooms (n)  ─── relay_booth_id → booths.id (nullable FK, SET NULL)
        └── room_memberships (n) ─── user_id → users.id
        └── meeting_reports (n) ─── event_id → events.id
  └── booths (n)
        └── invite_tokens (n)
        └── booth_memberships (n) ─── user_id → users.id

users (1)
  └── event_memberships (n) ─── event_id → events.id
  └── room_memberships (n) ─── room_id → rooms.id
  └── booth_memberships (n) ─── booth_id → booths.id
  └── hosting_requests (n) ─── at most one with status 'open'
```

---

## Table Schemas

### `events`

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `slug` | String(64) UNIQUE | validated: lowercase alphanumeric + hyphens; used in URLs and booth identity |
| `display_name` | String(200) | — |
| `listener_join_code` | String(64) nullable | Unique code for listener portal access |
| `transcription_api_enabled` | Boolean | Default False; guards use of external transcription APIs |
| `openai_api_key` | Text nullable | Fernet-encrypted via `portal.crypto.encrypt_val` |
| `deepgram_api_key` | Text nullable | Fernet-encrypted |
| `nvidia_api_key` | Text nullable | Fernet-encrypted |
| `elevenlabs_api_key` | Text nullable | Fernet-encrypted |
| `translation_openai_api_key` | Text nullable | Fernet-encrypted |
| `openrouter_api_key` | Text nullable | Fernet-encrypted |
| `gemini_api_key` | Text nullable | Fernet-encrypted |
| `anthropic_api_key` | Text nullable | Fernet-encrypted |
| `groq_api_key` | Text nullable | Fernet-encrypted |
| `created_at` | DateTime(tz) | UTC |

Cascade: deletes rooms + booths when event is deleted.

---

### `rooms`

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `event_id` | FK → events.id CASCADE | — |
| `display_name` | String(200) | — |
| `eventyay_room_id` | String(200) nullable | Future Eventyay room linkage |
| `jitsi_url` | String(500) nullable | Full Jitsi meeting URL for this room; overrides default |
| `relay_booth_id` | FK → booths.id SET NULL nullable | Points to the booth whose WHEP stream is relayed in this room |
| `floor_transcription_enabled` | Boolean | Default False |
| `floor_transcription_provider` | String(20) | Default `'local'` |
| `floor_transcription_model` | String(40) | Default `'tiny'` |
| `floor_language_code` | String(10) nullable | — |
| `floor_translation_enabled` | Boolean | Default False |
| `floor_translation_provider` | String(50) nullable | — |
| `floor_translation_model` | String(100) nullable | — |
| `monitor_floor_enabled`, `monitor_meeting_enabled` | Boolean | Room Settings controls for interpreter monitor choices. Both default on (migration 049). |
| `floor_source_language_code` | String(20) | Default `'en'` |
| `floor_tts_enabled` | Boolean | Default False; controls whether TTS is generated for floor audio translations |
| `floor_tts_provider` | String(20) | Default `'deepgram'`; TTS engine — `'deepgram'` (cloud) or `'supertonic'` (self-hosted ONNX) |
| `floor_tts_voice` | String(50) | Default `'M1'`; Supertonic preset voice (M1–M5, F1–F5) |
| `audio_delay_ms` | Integer | Default 0; optional listener-side WHEP playback delay for all sources in the room |
| `created_at` | DateTime(tz) | UTC |

---

### `booths` (mapped as `DBBooth` in Python)

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `event_id` | FK → events.id CASCADE | — |
| `room_id` | FK → rooms.id CASCADE | — |
| `language_code` | String(2) | ISO 639-1; validated by `validate_language_code` |
| `language_name` | String(100) | Human-readable (e.g. "French") |
| `transcription_enabled` | Boolean | Default False |
| `transcription_provider` | String(20) | Default `'local'`; validated against `ProviderEnum` |
| `transcription_model` | String(20) | Default `'tiny'`; validated against `ALLOWED_MODELS` |
| `broadcast_unlocked` | Boolean | Default False; allows unauthenticated ingest |
| `translation_enabled` | Boolean | Default False |
| `translation_provider` | String(50) nullable | — |
| `translation_model` | String(100) nullable | — |
| `caption_seq` | Integer | Default 0; last final-caption `seq` published for this booth, allocated atomically so it survives handovers, reconnects and restarts (#1365) |
| `created_at` | DateTime(tz) | UTC |

Unique index on `(event_id, language_code)` — one booth per language per event.

**`mediamtx_path` is a runtime property** — NOT stored: `make_mediamtx_path(event.slug, language_code)` requires `event` relationship to be loaded.

---

### `invite_tokens`

| Column | Type | Notes |
|---|---|---|
| `token` | String(64) PK | `secrets.token_hex(32)` — 32 bytes of entropy |
| `booth_id` | FK → booths.id CASCADE | — |
| `role` | String(20) | Validated against `portal.roles.ALL_ROLES` |
| `label` | String(200) | Human label for admin panel display |
| `expires_at` | DateTime(tz) nullable | None = never expires |
| `used_at` | DateTime(tz) nullable | Set on redemption; non-null = used/revoked |
| `created_by` | String(200) | Admin email or identifier |
| `created_at` | DateTime(tz) | UTC |

Properties: `is_expired` (compares UTC), `is_used` (used_at is not None).

---

### `users`

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `email` | String(200) UNIQUE | Stored lowercase; indexed |
| `display_name` | String(200) | — |
| `password_hash` | String(200) | bcrypt via `portal.auth.hash_password` |
| `is_active` | Boolean | Default True; deactivated users cannot login |
| `is_admin` | Boolean | Default False; grants full admin panel access |
| `last_sign_in_at` | DateTime(tz) nullable | UTC; most recent qualifying sign-in, or unset if not recorded since tracking began |
| `created_at` | DateTime(tz) | UTC |

---

### `event_memberships`

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `user_id` | FK → users.id CASCADE | — |
| `event_id` | FK → events.id CASCADE | — |
| `role` | String(20) | e.g. `event_owner` |

Unique on `(user_id, event_id)` — one role per user per event.

---

### `room_memberships`

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `user_id` | FK → users.id CASCADE | — |
| `room_id` | FK → rooms.id CASCADE | — |
| `role` | String(20) | e.g. `room_coordinator` |

Unique on `(user_id, room_id)`.

---

### `booth_memberships`

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `user_id` | FK → users.id CASCADE | — |
| `booth_id` | FK → booths.id CASCADE | — |
| `role` | String(20) | e.g. `interpreter` |

Unique on `(user_id, booth_id)`.

---

### `transcript_segments`

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `room_id` | FK → rooms.id CASCADE | — |
| `booth_id` | FK → booths.id SET NULL, nullable | `NULL` for floor audio, once the booth is removed (its transcript is kept, #1364), and once the booth's language code changes (the transcript stays under its old language, #1366) |
| `language_code` | String(10) | `floor` or the booth's language; readers select by `(room_id, language_code)` |
| `text` | Text | The final canonical transcription text |
| `created_at` | DateTime(tz) | UTC |

Indexes: `(room_id, language_code, created_at, id)` and `(booth_id)` (050). Deleting an event
deletes the segments its booths recorded (`delete_event`).

---

### `transcript_translations`

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `segment_id` | FK → transcript_segments.id CASCADE | Links translation directly to canonical transcript |
| `language_code` | String(20) | ISO 639-1 target language |
| `text` | Text | The translated text |
| `created_at` | DateTime(tz) | UTC |

Unique index on `(segment_id, language_code)`.

---

### `interpreter_attendance`

One row per visit to an interpreter booth (#1215). Written in batches by `portal/attendance.py`
(`AttendanceTracker.flush`, every 60 s and at shutdown), never on the WebSocket path.

| Column | Type | Notes |
|---|---|---|
| `id` | String(32) PK | Generated in memory when the visit starts; flushes upsert by it |
| `event_id` | FK → events.id CASCADE | Resolved from the booth's event slug at flush time |
| `room_id` | Integer nullable | Plain value, no FK, so records outlive a removed room |
| `language_code` | String(10) | Booth language |
| `user_id` | FK → users.id SET NULL, nullable | Registered user who joined |
| `invite_public_id` | String(32) nullable | `invite_tokens.public_id` used to join, for invite-link visitors |
| `display_name` | String(200) | Name typed on the booth page (fallback when there is no account) |
| `role` | String(32) | Booth role at join time |
| `joined_at` | DateTime(tz) | UTC |
| `left_at` | DateTime(tz) nullable | Unset while open; on startup `close_stale_visits` sets it to `last_seen_at` |
| `last_seen_at` | DateTime(tz) | Last flush time of an open visit |
| `interpreting_seconds` | Integer | Seconds as active interpreter with `ingest_connected` and `mic_active` |

Index: `(event_id, joined_at)`, `user_id`.

---

### `usage_records`

What each event used, per UTC hour (#1166). Written in batches by `portal/usage.py`
(`UsageMeter.flush`, every 60 s, soon after a transcription worker stops, and at shutdown), never on the
live path: each flush adds to the row for its hour. `usage_metrics` (API key events) is unchanged.

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `event_id` | FK → events.id CASCADE | Resolved from the event id or slug the counter was recorded with |
| `room_id` | Integer nullable | Plain value, no FK, so usage outlives a removed room |
| `service` | String(20) | `transcription`, `translation`, `speech` (AI voice), `listening`, `listeners` |
| `provider` | String(32) | Engine provider; for listening, `webrtc` (WHEP audio) or `ai_translation` (`/ws/tts`) |
| `model` | String(100) | Model, or the voice for `speech`; empty for listening |
| `language_code` | String(10) | Booth language or `floor` (transcription), target language (translation, speech), channel (listening) |
| `unit` | String(16) | `seconds`, `characters` or `connections` |
| `quantity` | Float | Amount in `unit`; adds up across rows |
| `period_start` | DateTime(tz) | Start of the UTC hour |
| `updated_at` | DateTime(tz) | Last flush that added to the row |

Unique index `uq_usage_records_bucket` on `(event_id, period_start, room_id, service, provider, model, language_code)`.
Unique partial index `uq_usage_records_bucket_no_room` on the same columns without `room_id`, where `room_id IS NULL`, so
roomless usage also gets one row per bucket.

---

### `booth_live_state`

What a live booth needs to survive a portal restart (TD-03). One row per booth with
something live, written by `portal/booth_recovery.py` shortly after the in-memory
`BoothRegistry` changes (never on the WebSocket path) and read back at startup.

| Column | Type | Notes |
|---|---|---|
| `booth_id` | String(200) PK | Registry key; not a foreign key, so a row never blocks deleting a booth |
| `language`, `channel_id`, `room_id` | | Booth identity used to rebuild the registry entry |
| `broadcast_unlocked` | Boolean | Mission Control's Go Live switch |
| `active_participant_id` | String(64) nullable | Active interpreter, restored as a disconnected placeholder |
| `active_session_key` | String(100) nullable | `booth_session_key` of the active interpreter; only that session may reclaim the slot, naming the participant or rejoining without an ID (reloaded tab) |
| `active_display_name`, `active_role`, `active_user_id`, `active_invite_public_id` | | Placeholder details (attendance) |
| `active_mic_active`, `active_ingest_connected` | Boolean | So listeners keep seeing the booth live while the interpreter reconnects |
| `updated_at` | DateTime(tz) | Refreshed every 60 s for live booths; rows older than `BOOTH_STATE_MAX_AGE_SECONDS` are not restored |

A booth with Go Live off and no active interpreter has no row.

---

### `room_translation_languages` & `booth_translation_languages`

| Column | Type | Notes |
|---|---|---|
| `id` | Integer PK | — |
| `room_id` / `booth_id` | FK CASCADE | Target entity |
| `language_code` | String(20) | ISO 639-1 target language |
| `language_name` | String(100) | Human readable |
| `enabled` | Boolean | Default True |
| `tts_enabled` | Boolean | Room table only. Default True; False for an AI captions language (`ai_text`: translated, never spoken). Migration 035 |

Tracks which languages the translation worker should generate for a given room or booth.

---

## Alembic Migration Chain

| ID | File | What it adds |
|---|---|---|
| 001 | `001_initial_schema.py` | `events`, `rooms`, `booths`, `invite_tokens` |
| 002 | `002_add_users.py` | `users` table |
| 003 | `003_event_memberships.py` | `event_memberships` |
| 004 | `004_booth_memberships.py` | `booth_memberships` |
| 005 | `005_add_jitsi_url_to_room.py` | `rooms.jitsi_url` column |
| 006 | `006_add_relay_booth_id_to_room.py` | `rooms.relay_booth_id` FK |
| 007 | `007_add_transcription_config.py` | `booths.transcription_enabled`, `booths.transcription_model` |
| 008 | `008_add_and_encrypt_api_keys.py` | `booths.transcription_provider`, `events.{openai,deepgram,nvidia,elevenlabs}_api_key`, `events.transcription_api_enabled` |
| 009 | `009_add_floor_transcription.py` | `rooms.floor_transcription_enabled`, `rooms.floor_language_code`, `rooms.floor_transcription_provider`, `rooms.floor_transcription_model` |
| 010 | `010_add_transcriptsegment_model.py` | `transcript_segments` table |
| 011 | `011_add_translation_models.py` | `transcript_translations`, `room_translation_languages` tables, translation API keys in `events`, floor translation settings in `rooms` |
| 012 | `012_add_booth_translation_settings.py` | `booth_translation_languages` table, `booths.translation_enabled/provider/model` |
| 013 | `013_add_broadcast_unlocked_to_booths.py` | `booths.broadcast_unlocked` column |
| 014 | `014_rbac_refactor.py` | `room_memberships` table, `events.listener_join_code` |
| 015 | `015_add_floor_tts_enabled.py` | `rooms.floor_tts_enabled` |
| 016 | `016_add_room_audio_delay.py` | `rooms.audio_delay_ms` |
| 017 | `017_add_tts_provider_fields.py` | `rooms.floor_tts_provider`, `rooms.floor_tts_voice` |
| 018 | `018_add_authtoken_and_user_email_verified.py` | `users.email_verified`, `auth_tokens` table |
| 019 | `019_add_api_keys_and_usage_metrics.py` | `api_keys`, `usage_metrics` tables |
| 020 | `020_multi_room_architecture.py` | multi-room booth support (`booths.room_id`, unique index `(room_id, language_code)`) |
| 021 | `021_add_oauth2_and_developer_platform_models.py` | `oauth_clients`, `oauth_tokens`, `developer_accounts`, `oauth_audit_logs` |
| 022 | `022_add_webhooks.py` | `webhooks`, `webhook_deliveries` tables |
| 023 | `023_phase_4_models_update.py` | model relationships and index updates |
| 024 | `024_make_oauth_audit_logs_client_id_nullable.py` | nullable `client_id` in audit logs |
| 025 | `025_program_ingest.py` | `rooms.floor_source`, `rooms.program_key_hash`, `rooms.program_key_expires_at`, `rooms.program_sync_offset_ms`, `rooms.floor_caption_seq` |
| 026 | `026_program_sender_session.py` | `rooms.program_session_id`, `program_connected_at`, `program_disconnected_at` |
| 027 | `027_meeting_agent.py` | `rooms.meeting_agent_enabled` (desired state for Jitsi floor agent) |
| 028 | `028_program_relay.py` | `rooms.program_ingest_mode`, `rooms.program_relay_server`, `rooms.program_relay_key_enc`, `rooms.program_relay_updated_at` |
| 029 | `029_add_can_host_to_users.py` | `users.can_host`, `users.hosting_requested_at`, `hosting_invitations` table |
| 030 | `030_hosting_requests.py` | `hosting_requests` table with partial unique index for open requests |
| 031 | `031_add_ai_interpretation_settings.py` | `rooms.floor_ai_interpreter_persona`, `rooms.floor_ai_interpretation_style`, `rooms.floor_ai_vocabulary_enabled`, `ai_vocabulary_entries` table |
| 032 | `032_remove_support_role.py` | Removes the obsolete support role |
| 033 | `033_add_index_booths_event_id.py` | Index on `booths.event_id` |
| 034 | `034_email_notifications.py` | Transactional email templates, settings, revisions, and delivery outbox |
| 035 | `035_per_language_voice.py` | `room_translation_languages.tts_enabled` |
| 036 | `036_add_sessions_valid_after_to_users.py` | `users.sessions_valid_after` |
| 037 | `037_add_revoked_at_to_invite_tokens.py` | `invite_tokens.revoked_at` |
| 038 | `038_add_public_id_to_invite_tokens.py` | `invite_tokens.public_id` |
| 039 | `039_add_atlascloud_api_key.py` | AtlasCloud API key setting |
| 040 | `040_add_last_sign_in_at_to_users.py` | Nullable `users.last_sign_in_at` |
| 041 | `041_add_interpreter_attendance.py` | `interpreter_attendance` table (#1215) |
| 042 | `042_add_booth_live_state.py` | `booth_live_state` table (TD-03) |
| 043 | `043_add_live_demo_settings.py` | `live_demo_settings` singleton for the home-page live demo |
| 046 | `046_live_demo_room_ai.py` | Transitional room-linked demo settings and daily limit |
| 047 | `047_live_demo_independent_ai.py` | Independent demo providers, models, encrypted keys, persona/style; removes room link |
| 044 | `044_youtube_connections.py` | `youtube_connections` table (one per event), `rooms.youtube_broadcast_id`, `rooms.youtube_stream_id` (#1087) |
| 051 | `051_keep_transcripts_on_booth_delete.py` | `transcript_segments.booth_id` FK becomes `ON DELETE SET NULL`, so removing a booth keeps its transcript (#1364) |
| 052 | `052_youtube_captions_language.py` | `rooms.youtube_captions_language` — the room's YouTube CC track language (#1087, plan 006) |
| 053 | `053_add_booth_caption_seq.py` | `booths.caption_seq` durable interpreter-booth caption sequence (#1365) |
| 054 | `054_add_usage_records.py` | `usage_records` table: hourly usage per event, room, service, provider, model and language (#1166) |

Run migrations: `uv run alembic upgrade head`

---

## Key CRUD Functions (`portal/database.py`)

| Function | Table | Notes |
|---|---|---|
| `create_event`, `get_event_by_slug`, `get_event_by_id`, `list_events`, `delete_event` | events | — |
| `create_room`, `get_room_by_id`, `list_rooms_for_event`, `delete_room` | rooms | — |
| `create_booth`, `get_booth_by_id`, `list_booths_for_event`, `list_booths_for_room`, `delete_booth` | booths | `get_booth_by_id` joinedloads `event` for `mediamtx_path` property |
| `create_invite_token`, `get_invite_token`, `redeem_invite_token`, `list_tokens_for_booth`, `revoke_invite_token` | invite_tokens | `redeem_invite_token` raises ValueError on used/expired |
| `create_user`, `get_user_by_email`, `get_user_by_id`, `list_users`, `update_user_active`, `delete_user` | users | — |
| `set_event_membership`, `remove_event_membership`, `list_memberships_for_user`, `list_memberships_for_event` | event_memberships | upsert pattern |
| `set_room_membership`, `remove_room_membership`, `list_memberships_for_room`, `list_room_memberships_for_user` | room_memberships | upsert pattern |
| `set_booth_membership`, `remove_booth_membership`, `list_memberships_for_booth`, `list_booth_memberships_for_user` | booth_memberships | upsert pattern |
| `create_hosting_request`, `get_hosting_request`, `get_open_hosting_request`, `list_open_hosting_requests`, `count_open_hosting_requests`, `close_hosting_request`, `close_open_hosting_request` | hosting_requests | `close_*` records the outcome and clears `users.hosting_requested_at` |

### Session Pattern

```python
from portal.database import get_session
async with get_session() as session:
    # session.begin() is entered automatically
    result = await some_crud_fn(session, ...)
    # auto-commit on exit, auto-rollback on exception
```

### Engine Configuration

- Lazy init on first use via `_get_engine()`.
- `configure(url)` overrides engine (used in tests).
- `init_db()` creates all tables without Alembic (tests only).
- `dispose()` disposes connection pool.
## Migration 030 — hosting access requests (#768)

Table `hosting_requests`: `user_id` (FK users, CASCADE), `organization`, `event_name`,
nullable `event_starts_on` / `event_ends_on` (Date), `languages`, `message`, `status`
(`open` | `granted` | `declined`), `decline_reason`, `decided_by_user_id` (FK users,
SET NULL), `decided_at`, `created_at`. The partial unique index
`uq_hosting_requests_open_user` (`WHERE status = 'open'`) allows one open request per
user. Handled requests are kept for the record. `users.hosting_requested_at` mirrors
the open request's creation time and is cleared when it is handled; the homepage demo
form no longer sets it.

## Migration 031 — AI interpretation settings and vocabulary entries (#639)

Room fields: `floor_ai_interpreter_persona` (Text, nullable), `floor_ai_interpretation_style`
(Text, nullable), `floor_ai_vocabulary_enabled` (Boolean, default true).
Table `ai_vocabulary_entries`: indexed glossary terms scoped to event, room, or booth.
Fields: `id`, `event_id`, `room_id` (nullable), `booth_id` (nullable), `source_term` (String(255)),
`target_language` (String(20), default `all`), `target_term` (String(255)), `description` (Text),
`case_sensitive` (Boolean, default false), `match_type` (String(20), `phrase` default | `exact`),
`priority` (Integer, default 0), `created_at`. Scopes cascade on delete.

## Migration 028 — RTMPS relay mode (#749)

Room fields: `program_ingest_mode` (`whip` default | `rtmps` (extra RTMPS destination, #1087;
no migration needed) | `rtmps_relay`; binds the program key to its transport), nullable `program_relay_server` (normalized allow-listed RTMPS
URL), `program_relay_key_enc` (Fernet ciphertext of the YouTube stream key; write-only,
never serialize or log) and `program_relay_updated_at`. Helpers live in
`portal/program_relay.py` (`store_destination`, `clear_destination`, `destination`).

## Migration 044 — Sign in with YouTube (#1087)

Table `youtube_connections` (model `YouTubeConnection`), one row per event (unique
`event_id`, cascade on event delete): `channel_id` (String(64)), `channel_title`
(String(200)), `refresh_token_enc` (Text, Fernet ciphertext of the Google refresh token;
write-only, never serialize or log), `scope` (String(500)), nullable
`connected_by_user_id` (→ `users.id`, SET NULL), nullable `last_error` (String(300), the
"sign in again" message), `connected_at` (sign-in time), `created_at`, `updated_at`. Room fields: nullable
`youtube_broadcast_id` (String(32)) and `youtube_stream_id` (String(64)). Helpers live in
`portal/youtube_account.py` (`get_connection`, `link_broadcast`, `unlink_event_rooms`).

## Migration 052 — Captions on YouTube (#1087, plan 006)

`rooms.youtube_captions_language` (nullable String(20)): `NULL` = off, `"floor"` = the
spoken language, otherwise one of the room's `room_translation_languages.language_code`.
Cleared by unlinking the broadcast, switching channel and disconnecting
(`unlink_event_rooms`). The caption ingestion URL is a secret and is never stored;
`portal/youtube_caption_sync.py` fetches it again after a restart.

## Migration 035 — per-language AI voice (#1005)

`room_translation_languages.tts_enabled` (Boolean, default true, server default true)
records whether an AI language is **AI voice** (spoken by floor TTS) or **AI captions** (`ai_text`)
(translated for reading only). Room setup writes it; `portal/tts/worker.py` synthesizes
only enabled languages with `tts_enabled`, and the listener page offers spoken
translation only for them. `rooms.floor_tts_enabled` stays the room-wide switch and is
on when at least one language is AI voice. Existing rows default to spoken, which keeps
rooms whose TTS was already on unchanged.

## Migration 034 — transactional email outbox (#962)

`email_templates` stores draft and published subject/HTML for every registered
notification type. `email_template_revisions` retains immutable published
versions. `email_deliveries` contains the encrypted rendered subject and HTML,
delivery status, retry lease and schedule fields, expiry, an optional
idempotency key and an optional `auth_token_id`. That ties an email carrying a
sign-in or invitation link to its `auth_tokens` row (a plain integer, not a
foreign key, so the id survives the token's deletion), so the outbox suppresses
it once the token is redeemed, revoked, expired or deleted. The worker in
`portal/notifications.py` claims due rows, retries failed sends with back-off,
marks pending rows past `expires_at` as expired, and erases the rendered
subject and HTML of finished deliveries after 30 days (the audit row stays).
No links or email content are shown in the administration history.
`email_settings` holds one row (id 1) of branding shared by every email:
`show_logo` (default true) and an optional https `logo_url` (empty means the
VoxBento logo served by the site). No row means the defaults.

## Migration 048 — meeting reports phase 2 (#1080)

Adds `events.meeting_analysis_auto` (default false: write a report when a channel's
captions stop), `meeting_reports.transcript_language` (nullable: the translation a
report read from `transcript_translations`; NULL for the spoken transcript) and
`meeting_reports.automatic` (default false). See `docs/meeting-analysis.md`.


## Migrations 055–056 — Meeting report transcript membership

`transcript_segments` and `transcript_translations` each have a stable, unique `row_key`. New meeting reports store the keys of analyzed rows in `meeting_reports.transcript_row_ids`, in prompt order. The Transcript tab skips deleted rows. Older reports without stable keys use the existing cutoff.

## Migration 045 — meeting reports (#1080)

Adds `events.meeting_analysis_enabled` (default false),
`events.meeting_analysis_provider` (default `local`) and
`events.meeting_analysis_model` (empty means the provider's recommended model),
and the `meeting_reports` table: `event_id`/`room_id` (CASCADE), `channel_id`
(`floor` or a booth language code, matching `transcript_segments.language_code`),
`channel_label`, `language_code`, `provider`, `model`, `status`
(`pending` → `running` → `done` | `failed`), `error`, `title`, `summary`
(the overview), `sections_json` (`[{heading, points}]`), `last_segment_id` (the
last transcript segment the report read), `session_started_at`/`session_ended_at`
(the session the report covers: a stretch of segments with no gap longer than
30 minutes), `covered_until` (the last line the report read, earlier than the
session end when the session was too long), `segment_count`,
`truncated`, `tokens_used`, `created_at`, `generated_at`. Index
`(room_id, created_at)` and partial unique index `uq_meeting_reports_room_in_progress`
(one `pending`/`running` report per room). CRUD: `create_meeting_report`, `list_meeting_reports`,
`get_meeting_report`. See `docs/meeting-analysis.md`.

## Migration 043 — home-page live demo settings

`live_demo_settings` holds one row (id 1), edited at `/admin/live-demo/`: `enabled`,
`voice_enabled`, `whisper_model` (`tiny`/`base`/`small`), `max_sessions`,
`max_session_seconds`, `sessions_per_ip_per_hour`, `max_targets` and `glossary`
(text, one entry per line: `term`, `term = translation` or `term = fr: translation`,
validated with the AI glossary rules). No row means the `LIVE_DEMO_*` environment
defaults with the demo off (an Admin switches it on), and `LIVE_DEMO_ENABLED=false` keeps the demo off whatever the row says.
`portal/live_demo.py` reads it through a ~10 s cache that saving replaces.

Migration 046 adds `ai_source` and `daily_minutes` (default 120). Migration 047 removes
its transitional `room_id`, disabling previously room-linked demos without copying customer
keys. `ai_source` is now `built_in` or `custom`. Independent `speech_choice`,
`translation_choice`, `voice_provider`, `voice`, `persona`, `style` and three encrypted
service key fields belong to this singleton. `portal/live_demo_ai.py` resolves these settings.

## Migrations 036–038 — live booth session revocation

Migration 036 adds nullable `users.sessions_valid_after`; Admin demotion and
account deactivation advance it so existing booth sockets can be evicted.
Password recovery advances it in the password/reset-token transaction and
invalidates outstanding magic links. `redeem_auth_token` conditionally updates
only unused, unexpired tokens, preventing two requests from redeeming one token.
SQLite returns this value without timezone information; comparisons treat those
values as UTC. Migration 037 adds nullable `invite_tokens.revoked_at`.
Migration 038 adds a unique, non-null `invite_tokens.public_id`, backfilling
existing invitations without changing their bearer link tokens.

New participant JWTs carry that public ID as `token_id` for invitation revocation.
Legacy participant JWTs without `token_id` remain compatible until expiry but
cannot be individually matched to a revoked invitation. Apply migrations before
starting the new portal image. `portal/websockets/revocation.py` pushes scoped
closures; `portal/websockets/reaper.py` checks database state as a fallback.
These mechanisms retain the supported single-process deployment model.

## Migration 027 — managed meeting agent

Room field `meeting_agent_enabled` (Boolean, default false): the durable desired
state of the managed Jitsi floor agent. Only meaningful while `floor_source` is
`jitsi_bot`; enabling program ingest clears it. `portal/meeting_source.py`
reconciles it against floor-bot `/status` and restores state after a portal restart.

## Migration 025 — program floor ownership

Room fields: `floor_source` (default `jitsi_bot`), nullable `program_key_hash`
(PBKDF2-HMAC-SHA256 digest; never serialize), `program_key_expires_at`, `program_session_id`,
`program_connected_at`, `program_disconnected_at`, plus `program_sync_offset_ms`
and `floor_caption_seq` (both default 0). Source configuration uses a serialized
transaction; the MediaMTX auth callback reserves a session before negotiation.
Final floor sequence increments atomically and survives worker/portal restarts.
Raw credentials are only returned at create/rotate. YouTube keys exist only in
relay mode, encrypted (migration 028).

## OAuth Tables & Expiration Handling (#980)

- `oauth_authorization_codes`: stores authorization codes with `expires_at: DateTime(tz)`. Exposes `is_expired` property that normalizes SQLite-stripped naive datetimes to UTC-aware before comparison against `utc_now()`.
- `oauth_tokens`: stores access and refresh token hashes with `expires_at: DateTime(tz)`. Exposes `is_expired` property used across token exchange and `require_oauth_scope` API dependencies to enforce consistent expiry boundaries across SQLite and PostgreSQL backends.

## Migration 057 — Event-Scoped Webhook Subscriptions

- `webhook_subscriptions`: adds nullable `event_id` (`events.id`, `ON DELETE CASCADE`, indexed), nullable `oauth_client_id` (`oauth_clients.id`, `ON DELETE CASCADE`, indexed), and `ix_webhook_subs_dev_event_url` on `(developer_account_id, event_id, target_url)`.
- Active unscoped subscriptions belonging to approved developers with exactly one unambiguous active `webhooks:manage` `(oauth_client_id, event_id)` grant are bound in place (preserving `id` and `secret_key`); zero-grant or ambiguous multi-event/multi-client rows remain unscoped and are deactivated (`is_active = false`) to require scoped re-registration. On downgrade, scoped rows (`event_id IS NOT NULL`) are deactivated before dropping the new columns so rollback cannot leave active global hooks.
