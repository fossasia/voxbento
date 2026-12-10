# Streaming AI interpretation

The incremental interpretation path is opt-in. Set
`STREAMING_INTERPRETATION_ENABLED=true` on the portal and restart it to enable it.
The default is `false`, preserving the existing atomic translation and speech path.
This setting affects AI interpretation, not interpreter WHIP/WHEP audio.

## From recognition to playback

1. The caption aggregator compares consecutive cumulative STT hypotheses. It
   commits only their matching prefix, retaining two recognition units as
   revisable lookahead. A prefix normally needs four stable units; a real deadline
   can release shorter stable text after two seconds without another STT event.
   Commits contain at most 12 units. These defaults are configurable below.
2. The source window contains up to 1,024 characters of previously committed
   speech and 256 characters of uncommitted lookahead. Each translation task
   receives an immutable snapshot. LLM prompts use it to disambiguate the new
   segment and explicitly prohibit repeating previous speech or translating the
   lookahead. Persona, style and glossary still apply. Context is isolated by
   source stream and never depends on translation-completion order.
3. Hosted OpenAI-compatible, Anthropic and Gemini translators emit append-only
   deltas over HTTP server-sent events. Unread deltas coalesce in a text buffer;
   it and the full transcript are each capped by the 16,384-character segment
   limit. Slow speech or socket delivery does not suspend token production or
   retain the engine slot after inference ends. A provider's terminal event is
   required for success.
   Per-channel admission stays reserved until caption delivery, so a stalled
   legacy sender cannot admit unlimited completed segments. This reservation
   does not hold an engine slot.
4. Speech providers receive bounded phrases as translated text becomes available.
   A phrase prefers punctuation, otherwise complete words, with a 0.5-second
   deadline that does not reset with every incoming token. Fullwidth and
   ideographic clause marks also release phrases without trailing whitespace;
   ASCII punctuation still requires whitespace, preserving decimals. Deepgram receives up
   to two phrases concurrently while PCM reception continues.
5. PCM audio is forwarded as it arrives. The listener appends chunks to the
   existing Web Audio scheduler. It keeps a sentence's sequence open until the
   terminal marker arrives, so a faster successor cannot interrupt it. The
   scheduler retains its 250 ms buffer when starting after an underrun.

A final STT result reconciles the uncommitted tail without repeating the spoken
prefix. Recognition corrections inside an already spoken prefix cannot be
retracted; the source boundary is mapped through those edits while its unspoken
suffix remains eligible. Text is normalized to NFC before matching. CJK
ideographs and kana receive individual boundaries even without spaces; other
units are lexical words. This is a bounded heuristic, not a claim that interim
recognition is infallible or that short-prefix translation preserves every
language's sentence-level accuracy. Hypotheses over 16,384 characters or 4,096
units stop speculative commits and wait for the final result.

Deepgram, ElevenLabs, NVIDIA and OpenAI realtime hypotheses use this policy.
OpenAI items are ordered by their committed-audio predecessor IDs, since turn
completion can arrive out of order. In streaming mode its audio sender also
commits continuous voiced audio after the configured source interval instead of
waiting exclusively for silence. Batch recognizers, including local Whisper,
retain completed audio chunks, capped at the smaller of three seconds and the
configured interval. Settled text uses the same punctuation/word/deadline limits.
Deepgram and ElevenLabs reconnects flush settled text and discard the unconfirmed
interim tail. Shutdown joins active caption handlers as well as deadlines, so a
stopped stream cannot later publish or clear a caption. Room-less home-page demos
retain their existing behaviour.

Failed OpenAI realtime transcription items discard their unconfirmed tail too;
already committed captions remain available and the next item can proceed.

Uncaught batch-reader or inference-task failures reach the transcription worker
in both modes, including when streaming is disabled. The worker cleans up the
provider and capture process, then follows its existing one-second interruptible
retry delay. Stopping the worker interrupts that wait; normal EOF still drains
queued audio before the aggregator closes.

| Setting | Default | Meaning |
| --- | --- | --- |
| `STREAMING_INTERPRETATION_ENABLED` | `false` | Enable the incremental interpretation path. |
| `STREAMING_CAPTION_MIN_WORDS` | `4` | Stable recognition units needed for a normal early commit; 1–12, capped by the configured maximum. |
| `STREAMING_CAPTION_HOLDBACK_WORDS` | `2` | Uncommitted recognition units retained for lookahead; 1–8. |
| `STREAMING_CAPTION_MAX_WORDS` | `12` | Maximum units in a source commit; 4–50. |
| `STREAMING_CAPTION_MAX_SECONDS` | `2` | Deadline for available stable/settled text and cap on batch audio chunks/realtime OpenAI commit interval; 0.25–15 seconds. It cannot force an STT service to return text. |

## Provider behaviour

| Provider | Incremental behaviour |
| --- | --- |
| Hosted OpenAI-compatible translation, including Groq and OpenRouter | Chat-completion text deltas; reasoning fields are not spoken. |
| Anthropic translation | Text deltas; thinking and tool deltas are ignored. |
| Gemini translation | Text parts; thought parts are ignored. |
| Self-hosted chat translation | Incremental with `SELF_HOSTED_LLM_STREAMING=true`; otherwise a completed result through the existing reasoning filter. Enable only for templates that return speech-only content or explicit `<think>…</think>` blocks, with other reasoning in separate fields. |
| Local machine translation and LibreTranslate | Completed result per committed source chunk; audio can still stream as it is synthesized. |
| Deepgram Aura | Speak/Flush per bounded phrase on one socket per segment; audio reception runs concurrently. At most two outstanding phrases and 20 flushes per segment; any remaining text is coalesced into the last phrase. |
| ElevenLabs | One HTTP speech request per phrase, with PCM forwarded while the response is read. Requests include up to 100 characters each of preceding speech and already buffered following text for continuity; they never wait for additional lookahead. |
| Supertonic | In-process synthesis per phrase, using its existing inference lock and worker thread. |

Self-hosted reasoning that lacks an opening tag cannot be identified safely before
it is spoken. Leave `SELF_HOSTED_LLM_STREAMING=false` for those models. The
incremental adapter suppresses explicit thought blocks across token boundaries
and ignores separate reasoning fields; it never retries a partially spoken answer.
Local sequence-to-sequence models and MT APIs have no token-streaming contract:
they translate each short source commit once, then stream its speech. No model
or dependency download is introduced by enabling this feature.

Shorter source segments change translation context and can increase API requests.
Evaluate meaning, prosody, request limits and CPU real-time performance with the
languages and models used at an event before enabling this for its audience.
Streaming transport cannot remove a recognizer's delay, make inference run faster
than the available hardware, or fill a network outage with speech that has not
arrived. No fixed end-to-end latency is guaranteed by this setting.

## Delivery, errors and compatibility

Clients advertise chunk support with `?streaming=1` on the existing TTS WebSocket.
Version-1 frames then carry `audio_chunk_index` and `audio_final`. Audio indices
increase within a segment; the terminal frame carries the next index and no PCM.
Text-only updates do not consume an audio index. The first PCM index must be zero;
missing first, intermediate or final chunks mark speech as failed. Duplicate
audio indices cannot undo finality, and late chunks of an expired segment do not
replay speech. Switching channels resets the queue and stops scheduled sources.
When program presentation is delayed, chunks of one segment share a presentation
timer so a long offset does not exhaust the ordinary 512-update timer limit.

Older tabs receive the existing text-ready frame followed by one complete PCM
bundle. Their fallback audio is bounded to 8 MiB per segment. New clients do not
receive that atomic bundle as well. Existing subscription authorization and
revocation checks apply to both formats, retaining concurrent authorization checks.
The five-second streaming send budget includes waiting for authorization; legacy
audio keeps its existing delivery window on slower connections.
Initial and text-ready legacy updates run in one owned task outside the inference
and streaming-audio group. Streaming finality and the final atomic legacy bundle
have independent cleanup paths; legacy pending/text/final ordering is preserved.
Cancellation or a pipeline failure gives finalization a five-second grace period without restarting
that period on repeated cancellation. Interrupted or timed-out writes remove and
close their sockets (with a two-second close deadline). A streaming terminal frame
withheld by a failed authorization database check also closes that socket, because
no later frame is guaranteed to resolve it. Legacy database failures keep the
subscription and withhold the bundle, including atomic terminal/error bundles,
so a later bundle can recheck authorization. This also applies when streaming is
disabled. Nonterminal streaming database failures retain their subscriptions too.

Identical terminal updates are sent once. When translation completes after speech
failed, a terminal update with the completed text still refreshes caption history
without replaying audio.

Incremental translation output is capped at 16,384 characters. An already
completed result above that limit uses atomic delivery so its stored translation
and caption remain available. Hosted SSE events are bounded, including field
overhead and incomplete lines. Inference deadlines cover token reads rather than
time spent waiting for downstream speech to accept a token. Text announcements
and speech run in separate tasks; engine admission still covers the complete
inference call and is released before persistence and terminal delivery.

The listener requests chunks only while reading translations aloud. Text-only
listeners receive the full translated text once inference finishes, independently
of speech completion. If speech fails during translation, a new voice client can
skip it immediately; the completed translation later updates its existing history
row without replaying audio.

If translation fails after speech begins, already-rendered audio cannot be
retracted. The pipeline cancels its remaining work and sends a terminal error.
It never retries and repeats the spoken prefix. Speech failures release the next
ready segment while keeping text in history. Text-only reading delays are retained.

## Verification

Run the focused CPU-only checks:

```bash
uv run pytest tests/test_incremental_source.py tests/test_streaming_interpretation.py tests/test_streaming_delivery_lifecycle.py tests/test_streaming_boundaries.py -q
node tests/test_listener_event.js
PYTHONPATH=. uv run --with playwright==1.58.0 python tests/listener_streaming_browser.py
```

The browser rehearsal uses a real portal, database, authorized WebSockets and
Web Audio clock. AI HTTP/WebSocket endpoints return controlled translation events
and synthetic PCM; WHEP deliberately returns 503. It checks rendering before STT finalization and LLM completion,
controlled network jitter, underrun reanchoring, legacy delivery and first-rendered
latency with the same artificial source/provider timing profile in both modes. It does not measure
real provider inference latency, translation accuracy, voice quality or WHEP playback.

Protocol references:
[OpenAI chat streaming](https://platform.openai.com/docs/api-reference/chat-streaming),
[Anthropic streaming](https://platform.claude.com/docs/en/build-with-claude/streaming),
[Gemini streamed generation](https://ai.google.dev/api/generate-content), and
[Deepgram Flush](https://developers.deepgram.com/docs/tts-ws-flush), and
[OpenAI realtime transcription item ordering](https://developers.openai.com/api/docs/guides/realtime-transcription).
