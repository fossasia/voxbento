# VoxBento — Transcription Map

> Derived from `portal/transcription/` and `portal/booth_identity.py`. All facts from live implementation.

---

## Architecture Overview

There are two primary audio capture pathways: **Booth Audio** (interpreters) and **Floor Audio** (the main conference).

### 1. Booth Audio Pipeline
```
Active interpreter Go Live
        │
        ▼
   MediaMTX (RTSP port 8554)
   rtsp://mediamtx:8554/{event_slug}/{room_id}/{language_code}
        │
        ▼
   ffmpeg (spawned by transcription worker)
   -rtsp_transport tcp → PCM s16le mono at provider.sample_rate (16kHz, 24kHz for OpenAI) → stdout pipe
```

### 2. Floor Audio Pipeline
```
Jitsi Meet Floor Conference
        │
        ▼
   floor-bot (Headless Chromium)
   Joins as "VoxBento FloorBot", captures audio via PulseAudio
        │
        ▼
   ffmpeg (spawned by floor-bot)
   Encodes to Opus → RTSP tcp push to MediaMTX:8554/{event_slug}/{room_id}/floor
```

### 3. Transcription & Translation Flow
```
   RTSP Stream (Floor or Booth)
        │
        ▼
   TranscriptionProvider.run_stream()
        │
        ▼
   CaptionAggregator (aggregator.py)
   partial / final / chunk events
   Sentence split threshold: ≥5 words at punctuation boundary
        ├───────────────────────────────────────────────────────┐
        ▼                                                       ▼
   Database (TranscriptSegment)                            broadcast_transcription()
        │                                                  (WebSocket /ws/captions)
        ▼
   Translation Worker (translations/worker.py)
   Reads 'final' segments → _translate_and_broadcast()
        │
        ▼
   Database (TranscriptSegment target_language)
        │
   broadcast_translation() (WebSocket /ws/captions/{target_booth_id} as 'translated_caption')
        │
        ▼
   TTS Worker (tts/worker.py)
   Reads 'final' translated segments → buffers punctuation → routes to TTS provider
   (Deepgram Aura cloud WebSocket, ElevenLabs v4 cloud HTTP stream, OR Supertonic self-hosted in-process ONNX)
        │
        ▼
   broadcast_bundle() (WebSocket /ws/tts/{room_id}/{language_code}/{booth_id}) -> AudioScheduler -> Web Audio API
   Transmits structured binary frames (version byte, 4-byte header length, JSON header with text & metadata, optional 24 kHz mono PCM audio).
   Client uses a jitter-buffered playback queue (audio-scheduler.js) to schedule
   each audio segment seamlessly after the previous one ends, with comfort noise
   during gaps. See portal/static/js/audio-scheduler.js.
```

---

## Module Index

| File | Responsibility |
|---|---|
| `portal/transcription/__init__.py` | Re-exports public API; holds `shared_http_client` (AsyncClient) |
| `portal/transcription/constants.py` | `ProviderEnum`, `ALLOWED_MODELS` dict |
| `portal/transcription/worker.py` | `transcription_worker`, `start_transcription_worker`, `stop_transcription_worker`; `active_workers`/`active_processes` dicts |
| `portal/transcription/aggregator.py` | `CaptionAggregator`, `CaptionState`, `RunningTranscript` (deduplicates cumulative legacy provider results) — partial/final merging, forced finalization; opt-in stable-prefix commits, deadlines anchored to buffered text, immutable rolling source windows; shutdown joins active handlers and deadlines; Deepgram/ElevenLabs reconnects discard unconfirmed tails while flushing settled text |
| `portal/transcription/stable_prefix.py` | Bounded agreement/holdback ledger for revisable STT hypotheses; maps committed boundaries through source edits without replay |
| `portal/transcription/realtime_turns.py` | Orders OpenAI transcript items by committed-audio predecessor IDs before releasing partials/finals |
| `portal/transcription/providers/base.py` | `TranscriptionProvider` ABC, `ProviderConfig`, `BoothTranscriptionState`, `pcm_to_wav`, `get_api_key` |
| `portal/transcription/vocabulary.py` | Glossary source terms for recognition and spelling (`load_speech_vocabulary`, `CaptionSpelling`), read once per worker start (#1164) |
| `portal/transcription/providers/local.py` | `LocalProvider` — faster-whisper CPU; model cache + LRU eviction; passes `config.terms` as `hotwords` |
| `portal/transcription/providers/openai.py` | `OpenAIProvider` — whisper-1 (REST) + gpt-4o-realtime (WebSocket) |
| `portal/transcription/providers/atlascloud.py` | `AtlasCloudProvider` — Seed ASR 2.0 async Audio API |
| `portal/transcription/providers/deepgram.py` | `DeepgramProvider` — nova-3/nova-2 WebSocket streaming; glossary source terms (up to 100 terms and 450 estimated tokens) sent as nova-3 `keyterm`s or nova-2 `keywords=term:2`; settled chunks collected until `speech_final`/`UtteranceEnd` |
| `portal/transcription/providers/nvidia.py` | `NVIDIAProvider` — Parakeet-RNNT/CTC via Riva gRPC |
| `portal/transcription/providers/elevenlabs.py` | `ElevenLabsProvider` — scribe_v2_realtime WebSocket; glossary source terms (100 terms, 1,000 characters and an encoded URL budget) sent as repeated `keyterms`; reconnects without them if refused |
| `portal/translations/worker.py` | `TranslationWorker`: per-language translation dispatch (or one multi-target batch for capable registered models), timeouts and delivery; `ENGINES` maps each provider to its `TranslationEngine`; `scheduler_for` gives each local model, the self-hosted server and each event on a hosted provider one shared `TranslationScheduler` |
| `portal/translations/scheduler.py` | `TranslationScheduler`: at most `max_concurrency` engine calls in flight; rooms take turns, then languages, and a room below its fair share of slots goes first; per-language limits (2 running, 15 admitted in all, waiting or running; a segment beyond that is dropped as `stale`, like one past the lag budget). Batched worker segments use one shared source-stream channel (same 2-running/15-admitted bounds) rather than one queue entry per language.; listeners are rechecked on engine admission and stale jobs obey the configured lag budget. The live demo's local translations use it too |
| `portal/translations/metrics.py` | `translation_metrics` (#1194): in-memory outcomes of the last 5 minutes (`translated`, `failed`, `stale`) per provider, model and room, with start lag and inference time. The worker records each segment once, and each language of a batched segment once; `by_model()` feeds the Admin **Translation health** section and `room()` the Mission Control status (`idle` / `healthy` / `lagging` / `failing`). Keeps at most 100,000 outcomes and reports `complete=False` while that cap cuts into the window. Resets when the portal restarts |
| `portal/translations/engine.py` | `TranslationEngine` interface (`translate_batch`, `translate_text`, append-only `translate_stream`), `Language`, `TranslationContext` (persona/style/glossary and rolling source fields), `EngineKind`; batch-only engines emit one completed streaming result |
| `portal/translations/stream_http.py` | Hosted translation SSE framing and text-only deltas for OpenAI-compatible, Anthropic and Gemini APIs; completion markers required, no retry after output |
| `portal/translations/rolling_context.py` | Immutable bounded previous-source/lookahead snapshot passed via task context to LLM prompts |
| `portal/translations/streaming.py` | Opt-in translation/TTS concurrency, coalesced unread text bounded by the segment character cap, independent text/PCM delivery and legacy atomic fallback; engine admission stays in the worker and is not held by downstream delivery waits |
| `portal/translations/providers/` | Backends: `LocalProvider` (NLLB-200, MADLAD-400 and M2M100 through CTranslate2, an engine itself) and the prompt-based cloud providers, wrapped by `ProviderEngine` in `base.py` |
| `portal/translations/constants.py` | Translation providers and the hosted models offered for each; the self-hosted list comes from the registry |
| `portal/translations/registry.py` | `TranslationModel`: one entry per self-hosted model (engine kind, pinned Hugging Face repo and revision, ISO 639-1 to model language codes, memory, capabilities, licence, and how the languages are tagged: NLLB-style language tokens or a MADLAD `<2xx>` target tag), tokenizer type when the repository names none; `get_translation_model()` |
| `portal/translations/prompts.py` | Contextual prompt construction incorporating room AI persona and style instructions |
| `portal/translations/vocabulary.py` | AI interpretation vocabulary & glossary resolution, CSV import/export, and matching |
| `portal/tts/worker.py` | `synthesize` collects an atomic result; `synthesize_stream` forwards provider PCM chunks through a callback |
| `portal/tts/text_stream.py` | Bounded spoken phrases from append-only text, with punctuation, word/character limits and a deadline that does not cancel provider token reads |
| `portal/tts/providers/` | `TTSProvider` ABC + factory; `DeepgramTTSProvider` (Aura WebSocket), `ElevenLabsTTSProvider` (Eleven v4 Turbo → v4 over `/v1/text-to-dialogue/stream`, `pcm_24000`) and `SupertonicTTSProvider` (in-process ONNX, 44.1k→24k resample) |
| `portal/tts/constants.py` | `DEEPGRAM_VOICE_MAPPING` (language→Aura voice) plus Supertonic preset voices, language map, and supported languages; `ELEVENLABS_DEFAULT_VOICE_ID` and `ELEVENLABS_SUPPORTED_LANGS` (Eleven v4, Thai included) |

---

## Providers

| `ProviderEnum` value | Class | Models | Auth | Protocol |
|---|---|---|---|---|
| `local` | `LocalProvider` | `tiny`, `base`, `small`, `medium`, `large-v2`, `large-v3` | None | CPU inference via `faster-whisper` (in thread pool) |
| `openai` | `OpenAIProvider` | `whisper-1`, `gpt-live-transcribe` (rooms also offer `gpt-4o-mini-transcribe`, `gpt-4o-transcribe`, `gpt-realtime-whisper`; retired `gpt-4o-*-realtime-preview` stream as `gpt-live-transcribe`) | `openai_api_key` | REST (whisper-1, gpt-4o-*-transcribe) or WebSocket realtime (`?intent=transcription`) |
| `atlascloud` | `AtlasCloudProvider` | `bytedance/seed-asr-2.0` | `atlascloud_api_key` | Async JSON submit + prediction polling |
| `deepgram` | `DeepgramProvider` | `nova-3`, `nova-2` | `deepgram_api_key` | WebSocket streaming (with `numerals=true` for interpretation) |
| `nvidia` | `NVIDIAProvider` | `parakeet-rnnt`, `parakeet-ctc` | `nvidia_api_key` | Riva gRPC |
| `elevenlabs` | `ElevenLabsProvider` | `scribe_v2` | `elevenlabs_api_key` | — |

API keys are stored encrypted on the `events` table (`encrypted_*_api_key` columns).
`get_api_key(event, ProviderEnum.X)` decrypts via `portal.crypto.decrypt_val`.

External provider use requires `event.transcription_api_enabled = True`.

---

## Worker Lifecycle

### `start_transcription_worker(event_slug, language_code, booth_id, broadcast_callback, provider, model_size, config, transcription_language=None, room_id=None)`

1. Acquires `active_workers_lock`.
2. Returns immediately if worker already running for this `booth_id`.
3. Returns immediately if `len(active_workers) >= settings.max_transcription_workers` (default 10, configurable via `MAX_TRANSCRIPTION_WORKERS`).
4. Creates asyncio Task running `transcription_worker(...)`.
5. Stores in `active_workers[booth_id]` = `{task, provider, stderr_task}`.

### `transcription_worker(...)` (internal)

1. Builds the canonical MediaMTX path with `make_mediamtx_path(event_slug, room_id, language_code)` and prefixes it with `settings.mediamtx_rtsp_base`, producing `rtsp://mediamtx:8554/{event_slug}/{room_id}/{language_code}`.
2. Spawns ffmpeg: PCM s16le mono at `provider.sample_rate` (16kHz, 24kHz for OpenAI) via subprocess pipe.
3. Starts `stderr_task` to drain ffmpeg stderr (debug log only).
4. Calls `provider.run_stream(process, ...)` — blocks until stream ends.
5. `finally`: kills ffmpeg, removes from `active_workers`/`active_processes`.

### `stop_transcription_worker(booth_id)`

Cancels the asyncio Task and awaits it; removes from state dicts.

---

## Audio Chunking (default `run_stream` in `base.py`)

- Chunk size: `self.sample_rate * 2 * 3` bytes = 3 seconds of PCM (96000 bytes at 16kHz).
- Reader queues chunks into `asyncio.Queue(maxsize=2)`.
- Queue full → oldest chunk dropped; `booth_state.chunks_dropped_total` incremented.
- `consecutive_drops >= 3` → sends `[Server overloaded…]` error.
- Processor task calls `provider.process_chunk(chunk, …)` → text → `CaptionAggregator.handle_chunk(booth_id, text)`.

**`LocalProvider`** extends this with a 1-second overlap buffer (appends last 32000 bytes of previous chunk) and runs inference in `asyncio.to_thread`.

---

## CaptionAggregator Logic

| Method | Input | Behavior |
|---|---|---|
| `handle_partial(booth_id, text)` | streaming partial | Broadcasts `{type:"caption", status:"partial", text}`. Legacy mode force-finalizes at ≥50 words/≥15 seconds; opt-in mode commits agreed prefixes with lookahead and a deadline. Returns whether legacy limits force-finalized the text |
| `handle_final(booth_id, text)` | completed utterance | Broadcasts `{type:"caption", status:"final", text}`; resets state |
| `handle_chunk(booth_id, text)` | Whisper text chunk | Appends to buffer; splits on sentence boundary (`.?!`, the danda `।`/`॥`, Arabic `؟` and Urdu `۔`); broadcasts `final` for each sentence, `partial` for remainder |
| `handle_clear(booth_id)` | silence/endpoint | Broadcasts `{type:"caption", status:"clear"}` |

`RunningTranscript` (same module) sits in front of the aggregator for providers whose interim
text is the whole segment so far (NVIDIA Riva, ElevenLabs): it passes on only the words not yet
published in legacy mode, so a segment past the limits is split once instead of finalized again on every result.
Opt-in streaming forwards whole hypotheses to the stable-prefix ledger instead; the legacy word count does not trim them twice.
In scripts written without spaces (Japanese, Chinese, Thai) the text that grew onto the last
published token is passed on too, unless it is only punctuation, which would be a caption of its
own. After a cut a non-empty final decides what follows it: interim words it no longer has are
dropped, not published.

Final captions on a room's canonical floor feed allocate `seq` atomically from
`Room.floor_caption_seq` for both Jitsi and program ingest. The counter survives
worker replacement, provider retries, portal restarts and floor-source changes;
each room advances independently. Only program ingest attaches presentation-delay
metadata. Translation text and TTS frames carry the same sequence and segment UUID
as their source caption, so listeners can discard late audio without mistaking new
sentences for consumed segments.

Sequence allocation and the original-caption broadcast share a per-room lock
across aggregators; unrelated rooms do not wait for one another. If the DB fails,
original captions still arrive with their UUID and no sequence, and skip storage,
translation and TTS until allocation recovers. This avoids inventing a fallback
counter that could conflict with the durable stream. Missing/deleted rooms drop
pending finals rather than publishing an invalid sequence.

Interpreter booth finals follow the same rules with their own counter,
`DBBooth.caption_seq` (#1365), so a handover, WHIP reconnect or portal restart
that builds a new aggregator continues the booth's sequence instead of restarting
at 1. Allocation and broadcast share a per-booth lock; each booth and the floor
advance independently. Deleted booths drop pending finals. Only aggregators
without a room (the home-page demo) still number captions in memory. Migration
051 starts every booth at 0 because the old in-memory value was never stored;
as with the floor upgrade, a listener page left open across that deploy may
need one reload before translated speech resumes.

Each database-backed numbered final also carries `counter_id` and `source_order_us`.
The opaque counter UUID identifies the source row across restarts and handovers.
It incorporates the source kind, primary key and UTC creation time down to
microseconds so a recreated room or booth can reuse a SQLite key. After the
sequence commits, the aggregator stamps the original publication under the source
lock. This Unix microsecond value increases across clock ties and backsteps in
the single portal process. Ordering across restarts assumes a normally advancing
system clock. Compare `seq` within a counter and use publication order to
recognize late messages from a previous counter.

`transcription/timing.py` keeps `segment_counter` separate from program-only
`segment_timing`. Asynchronous tasks inherit both. `timing_metadata()` copies the
same counter and order into translated captions and every TTS header, including
pending, PCM, empty and error results. Demo, partial, clear and unnumbered
captions omit both fields.

Every published floor final is also offered to the room's YouTube caption track
(`youtube_captions.offer`, non-blocking), inside the same per-room lock so posts
follow allocation order. YouTube numbers its own posts, so a track set to the
floor's original text keeps receiving captions during an allocation outage; a
track set to a translated language pauses with translation. Dropped finals for
deleted rooms are not offered.

---

## Local Model Cache (`providers/local.py`)

- `_loaded_models: dict[str, ModelEntry]` — shared across all booths (process-global).
- `_active_booths_per_model` — ref count per model size.
- Eviction loop: runs every 15 minutes; evicts model if `refs == 0` and `last_used > 1 hour ago`.
- `WhisperModel(model_size, device="cpu", compute_type="int8")` — uses int8 quantisation.

---

## Glossary biasing (#1164)

- Every event worker calls `load_speech_vocabulary(event_slug, room_id, language_code)` once before ffmpeg retries. The worker copies its config with the scoped snapshot. The independent demo bypasses the worker.
- Floor captions inherit room and event terms. Booth captions also get their own entries. Deduplication prefers booth over room over event, then priority. High-priority winners (90+) go first, then scope and priority. Only source terms are used.
- Skipped when `room.floor_ai_vocabulary_enabled` is off. A database error or a lookup slower than `VOCABULARY_LOOKUP_TIMEOUT` (2 s) gives no terms; the worker never fails because of the glossary.
- `LocalProvider._run_inference` adds `hotwords` to `WhisperModel.transcribe` only when there are terms. `_hotwords(model_size, terms)` joins them and drops whole terms from the end until the string fits the `max_length // 2 - 1` (223) tokens faster-whisper keeps (`WhisperModel.get_prompt`), counted with `model.hf_tokenizer`; it logs a warning when it drops any, and is cached per model and term list. The call with `hotwords` runs once at `temperature=0.0` (no fallback ladder); if any segment fails faster-whisper's own fallback checks (`_needs_fallback`: compression ratio above 2.4, or average log-prob below -1.0 unless it is silence), the chunk is transcribed again with the plain call, without terms. This stops a long non-Latin glossary that makes Whisper loop on the hotwords from stalling a chunk for 20 s or more.
- Local Whisper and OpenAI chunk requests use up to 400 characters of joined terms. OpenAI retries the same audio without the prompt on HTTP 400 or 422. Deepgram and ElevenLabs fit the scoped snapshot to their own keyterm limits, including after ffmpeg retries.
- `CaptionAggregator` restores capitalization on whole matches before publishing partial and final text, including OpenAI realtime, AtlasCloud and NVIDIA. It skips lowercase-only names and matches that overlap a case-sensitive term in any applicable language and uses at most 100 names and 2,000 characters.
- Changes to the glossary apply the next time a worker starts; there is no mid-session refresh.

---

## Admin Integration

Guided room setup (`portal/room_setup.py`, owner-only `.../rooms/new` and
`.../rooms/{room_id}/setup`) sets floor transcription, translation-language rows,
and optional TTS together. AI delivery forces captions on; interpreter-only rooms
may disable them. Available cloud speech engines require the event key and
`transcription_api_enabled`; NVIDIA also requires its optional package and function
ID, and Supertonic requires its optional package. Local translation and voice
language support are checked on save. Advanced models are preserved when the
provider is unchanged. This configures the existing pipeline; audio still needs
to be connected through the room page's Room audio tab, and existing reconcilers own worker lifecycle.

Transcription is configured per-booth via:
- `POST /admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/transcription-settings`

If the booth is currently live (`state.active_interpreter_id is not None`), the worker is stopped and restarted immediately with the new config.

---

## Caption WebSocket

Clients subscribe to `/ws/captions/{booth_id}` (no auth).
Receives: `booth:state`, `caption {status: partial|final|clear, text}`.
Used by: listener pages, subtitling overlays.
## Program floor ingest (#690)

`portal/program_ingest.py` authenticates native MediaMTX floor publishes and
reconciles exactly one existing floor worker per room from one bulk path snapshot
per tick. Per-room locks isolate ownership work; the cross-room capacity lock
covers only its reservation transaction. Migration 025 selects
`jitsi_bot`/`program_ingest`; bot start is rejected for program-owned floors.
Credential invalidation commits before MediaMTX cleanup, and publisher
negotiation grace is tracked separately from an established stream disconnect.
WHIP Opus → canonical `{event}/{room}/floor` → FFmpeg first audio track → existing
provider/aggregator/storage/translation/TTS. PCM progress drives health separately
from video byte progress. Partial captions never synthesize speech.

Program floor final sequence is atomic/DB-backed. `transcription/timing.py` carries
per-segment receive-time/offset metadata through async translation tasks into text
and TTS frames. Listener `program-delivery.js` schedules presentation only. No true
encoder timecode is claimed. See `docs/program-stream-ingest.md` for capacity,
30-day key expiry, disconnect grace and test rehearsal requirements.

## Broadcast caption overlays

The event overview links to the owner-only **Caption overlays** workspace at
`/workspace/events/{event_id}/caption-overlays/` (`admin/caption_overlays.html`).
The live preview and styling controls load only on that dedicated page, not on
the overview; room and booth overlay links retain their default styling.

`portal/overlay_channels.py` builds the room/language catalog from all booths and
enabled floor/booth translation targets (including targets with no DBBooth). It
uses the same room/language keys as `translations/worker.py`; multiple producers
for one key share a feed. The overlay is a consumer, never a worker starter.
`subtitle-overlay.js` reconnects via the authenticated `/overlay/.../session`
route and keeps preview status off the video. See `website/docs/subtitle-overlays.mdx`.

Validation: `tests/test_overlay_access.py`, `tests/test_subtitle_overlay.js`,
`tests/test_overlay_connection.js`, and `tests/overlay_browser_smoke.py`. The latter
runs real Chromium against ephemeral HTTP/WS and an in-memory database, without
media services; it does not certify the native OBS/vMix compositor.
