# Program Stream Ingest (#690)

Keep streaming directly to YouTube; add VoxBento as a second destination.
VoxBento consumes the organizer's copy, not a YouTube watch/embed URL. It never
needs a YouTube stream key. This is not an OBS replacement or a YouTube relay; for a
single-output RTMPS workflow where VoxBento relays to YouTube, see
[RTMPS ingest with YouTube relay](program-relay.md).

## Transport and rollout

V1 supports **HTTPS WHIP with a bearer token**, Opus audio, and optional video.
Choose H.264 for broad encoder/browser compatibility. MediaMTX terminates WebRTC;
Caddy terminates HTTPS signalling. Media never flows through FastAPI. Streaming
tools without WHIP can instead send an authenticated **RTMPS** stream when the
operator opts in ([RTMPS as an extra destination](#rtmps-as-an-extra-destination)).
Plaintext RTMP and SRT are not supported; otherwise use a WHIP-capable output or
external distribution service, or retain the Jitsi floor bot.

The integration is pinned to MediaMTX **1.18.2**. The opt-in native transport test
uses **FFmpeg 8.1.2** (with the WHIP muxer), which is the tested reference encoder
workflow. OBS Studio 30+ exposes a native WHIP destination; vMix and hardware
encoders vary by build, so do the acceptance rehearsal below with the exact encoder
and second-output mechanism before an event. A single OBS output does not by itself
produce two simultaneous destinations.

Operator rollout (not an automatic deployment):

1. Back up the database. Apply migration 025 (`uv run alembic upgrade head`).
2. Deploy the portal, MediaMTX config and Caddy config together. The authentication
   callback is `/internal/media-auth` on the Docker network only. Caddy must reject
   `/internal/*`. Bind host ports 8000, 8888, 8889, 9997 and 8554 to loopback as in
   Compose. Set `MEDIAMTX_AUTH_HOOK_SECRET` to the same strong random value for the
   portal and MediaMTX (`openssl rand -hex 32`); Compose wires the value to both.
   The portal refuses production startup without it. Never forward 9997/8554 at
   the firewall. No public RTMP/SRT listener; RTMPS on 1936 opens only with the
   opt-in `docker-compose.rtmps.yml` or `docker-compose.relay.yml` override.
3. Set `PUBLIC_BASE_URL` to the actual HTTPS origin and `MEDIAMTX_WHIP_BASE` to
   the same public origin. Set `PROGRAM_INGEST_ENABLED=true` after validating
   this boundary. Default is off. Set the reachable public IP/domain in MediaMTX's
   `webrtcAdditionalHosts`, and allow UDP 8189. HTTPS uses TCP 443. Use trusted
   certificates/DNS; never send bearer tokens over public HTTP.
4. Validate with `docker compose config --quiet` and Caddy's configuration validator.
   Reload services through your normal deployment process. Changing the Compose
   file alone does not close already-published Docker ports until recreation.
5. Use **one portal worker/replica**. Ownership and rate limits are process-local,
   consistent with the existing BoothRegistry. Horizontal scaling needs shared
   coordination; it is not supported by this feature.

The same callback also authorizes interpreter booth paths (#783): the active
interpreter's browser presents a single-use ticket issued over the booth
WebSocket, so anonymous booth publishes are refused. Every public floor publish is room/token checked;
bot RTSP publishing is allowed only from private addresses while `jitsi_bot` owns
the floor. Read access remains the existing public listener model. Do not expose
the callback behind another proxy without equivalent blocking and private ports.

## Organizer setup

Open the event owner's room page (`/workspace/events/.../rooms/.../`).

1. Enable floor transcription, source language, and the provider/model. Configure
   the event API key/enablement when using a cloud STT provider. Configure desired
   translation languages and TTS provider/voice using the existing AI settings.
2. Enable Program Stream Ingest. This stops the bot and existing floor stream.
3. Copy the endpoint. Reveal/copy the one-time bearer token into the encoder's
   WHIP authorization field. In OBS choose the WHIP service. Do not put the token
   in a URL, screenshot, issue, browser storage, or log.
4. Keep the separate YouTube output running. Use a compatible multi-output
   capability/plugin or external distribution service if your encoder only has
   one stream output. VoxBento does not configure that third-party output for you.
5. Send Opus audio (silence is valid audio); video alone cannot be transcribed.
   The program feed reaches `{event_slug}/{room_id}/floor`. No bot launch is needed.

Tokens have 256 bits of randomness, a PBKDF2-HMAC-SHA256 storage digest with a
120,000-round work factor, and a 30-day expiry.
The digest is bound to `JWT_SECRET` (or its `SECRET_KEY` fallback). Rotating that
secret invalidates existing program-ingest tokens, so rotate each room's ingest
token after changing the server secret and before the next event.
Status/HTML never returns the token or digest. Rotation/revocation disconnects the
current session, including sessions still negotiating, and invalidates the old
token. Revocation is committed before media cleanup: if MediaMTX cannot confirm
the disconnect, the API returns `202` with `cleanup_pending: true`, the old token
remains invalid, and reconciliation retries cleanup. Revoke keeps program
ownership (it does not silently restart the bot).
“Switch to the online meeting” explicitly returns ownership; connect the meeting from the
room's **Room audio → From the online meeting** panel. Connecting the meeting while program ingest owns
the floor asks for confirmation, then performs the same switch.
All source changes affect VoxBento only, not the independent YouTube output.

### RTMPS as an extra destination

StreamYard, Restream, vMix, Zoom/Teams live streaming and OBS multi-output plugins
can add a **Custom RTMP** destination next to YouTube. In this mode VoxBento accepts
that second, authenticated RTMPS stream for captions, translation and TTS, while
YouTube keeps receiving the tool's own output, so a VoxBento outage never touches
YouTube. Nothing is relayed and `program-relay` is not needed. The server operator
turns it on once with `scripts/setup-youtube-relay.sh --ingest-only`, which sets
`PROGRAM_RTMPS_ENABLED=true` through `docker-compose.rtmps.yml`
([server setup](program-relay.md#rtmps-ingest-only-no-relay)); until then the room page
does not show the option; ask the server operator to turn it on.

1. Room page → **Room audio → From streaming software** → **Add VoxBento as an extra
   destination**, then **Create stream key**.
2. In the streaming tool add a **Custom RTMP** destination and paste the **Server**
   (`rtmps://<host>:1936/{event_slug}/{room_id}`) and the **Stream key**
   (`floor?key=…`, shown once, valid 30 days). Tools with a single URL field use
   **Copy full URL**.
3. Keep the YouTube destination as it is and start streaming. *Encoder → VoxBento*
   turns **Connected**; captions start when audio arrives (send AAC audio).

The key is bound to RTMPS over TLS (`rtmpEncryption: strict`); it never works over
WHIP, and a browser-sender session secret never works over RTMPS. Which platforms
accept the `floor?key=…` key shape is being verified in
[plan 002 step 2](../plans/002-youtube-intake-spike.md); rehearse with your exact
tool before an event.

## Browser program-audio sender

For venue sound desks without a WHIP encoder, the event owner can publish the floor
directly from a dedicated sender page, opened in its own tab from the room page's
**Room audio → From a computer at the sound desk** panel (`GET /workspace/events/{id}/rooms/{id}/sender/`,
event owners only). Because the stream lives in that tab, owners can navigate the
rest of the console without stopping the floor. It selects a local
audio input (use a USB sound-desk feed), shows a live level meter, and publishes
Opus over authenticated WHIP to the same canonical `{event_slug}/{room_id}/floor`
path. Media never traverses FastAPI; the browser negotiates WebRTC with MediaMTX.

The sender uses a **short-lived room-scoped session secret**, not the 30-day encoder
token. `POST /admin/events/{id}/rooms/{id}/program-sender` mints a secret that
expires after `PROGRAM_SENDER_SESSION_TTL_SECS` (default 150s). The TTL bounds how
long a *new* publish may be authorized; it does not revoke a session that is already
connected, so an established browser broadcast is not kicked when the secret expires.
It is stored only as a PBKDF2 digest in `program_session_secret_hash`, is independent
of the encoder key (`program_key_hash`), and is accepted by the publish authorizer
alongside it. The secret lives only in page memory and is cleared on stop and page
hide. Apply migration 026 (`uv run alembic upgrade head`) with this feature.

Opening the sender leaves the current source in place. For a room using RTMPS ingest or YouTube relay, confirm the switch on the sender page and click **Start sending**. A successful switch retires the old encoder key. Automatic reconnects cannot authorize a transport switch.

Ownership stays explicit. Starting is rejected with `409` when another program-ingest
publisher — an external encoder or another browser sender — is live or still
negotiating on the floor; it never displaces one. The Jitsi floor bot is a deliberate
takeover on the owner's click: the bot is stopped first, then the floor is claimed.
Stopping releases only this sender's session — it clears the session secret and kicks
that session (and only when a browser session was actually open, so a rejected start
or stray Stop can never disconnect an encoder), leaving any encoder credential and the
`program_ingest` floor selection intact. Rotating/revoking/switching the source from
the ingest panel also invalidates any in-flight sender session. The sender UI state
machine covers sound check, connecting, live, muted, reconnecting, no-audio, permission-denied, and
stopped; on a transient WebRTC failure it drops the stale WHIP resource, releases the
old session, and reconnects with a fresh one. Reconnects never give up while the
owner wants to send: back-off doubles to a 30 s cap and retries immediately when the
browser comes back online. Only a refusal stops the sender: any 4xx except 429,
such as 409 (another source owns the floor) or 401/403/404 (lost access). A peer
that recovers by itself cancels any queued rebuild. Mute keeps the session and the floor but
sends silence (`track.enabled = false`); the meter keeps reading the input so the
operator can see the desk feed before unmuting. The page also holds a screen wake
lock, warns before the tab is closed while live, remembers the chosen input per room
in `localStorage`, re-opens a USB input that is unplugged and reconnected, and swaps
inputs in place with `replaceTrack`. A **sound check** (meter with a good / quiet /
clipping hint, plus a 5-second record-and-play-back) runs locally and is never
sent to listeners. Starting without `sync_offset_ms` keeps the room's saved
YouTube sync delay.

### Capturing a browser tab

The sender can also publish the audio of a browser tab instead of a local input, so a
stream playing in a normal tab (for example a YouTube live stream) reaches the floor
without sharing it into a Jitsi meeting and without the floor bot. This works in
Chrome and Edge only. Pick **Browser tab** as the source, tick the box
confirming you have the right to interpret and caption the stream, open the stream
yourself in another tab of the same browser, click **Start sending**, pick that tab
in the browser's share dialog and keep **Also share tab audio** ticked. Keep both
tabs open and do not let the computer sleep. Clicking the browser's **Stop sharing**
(or closing the shared tab) stops the sender; start again and pick the tab again,
because a tab cannot be re-shared without a click. Network drops reconnect without
asking for the tab again. Tab audio bypasses echo cancellation, noise suppression
and gain control like any other program feed, and the tab stays audible locally. The
chosen source is remembered per room in `localStorage`, and it cannot be changed
while sending, testing or recording a sound check. VoxBento never embeds or downloads YouTube:
it only captures what you explicitly share through the browser's picker.

The sender page also lists the room's caption overlay URLs (floor and any
translations) with copy buttons, so the operator can add the captions of the
shared stream to OBS or vMix without leaving the page. They appear once the room
has floor transcription and the event has a listener join code.

## Processing, recovery, and capacity

`WHIP → MediaMTX floor → FFmpeg (first audio track, PCM) → existing STT →
CaptionAggregator → stored final transcript → lazy translation → text then TTS`.

PCM is signed 16-bit mono, normally 16 kHz; the existing OpenAI worker uses
24 kHz. Existing interpreter paths and their publisher handoff are unchanged.
Only final text enters translation/TTS. Text broadcasts immediately after
translation, without waiting for synthesis. Failures remain isolated by language.

The reconciler polls every two seconds and reconstructs ownership from the DB
and live media state after restart. Pending publisher reservations count against
the default **10-program** limit; the existing **10-STT-worker** cap is shared
with interpreters. Tune `PROGRAM_INGEST_MAX_ROOMS`, CPU, bandwidth, provider quotas,
and available inference models together. A rejected second publisher never kicks
the first. Reconnects may wait for the **15-second disconnect grace** plus one poll
before their old reservation is released. Configure with
`PROGRAM_INGEST_DISCONNECT_GRACE_SECS`.

Replacing the event's speech-provider API key restarts affected floor processing
on the next reconciliation pass. Saving the same key again keeps the worker running.

Rooms of a deleted event are skipped by the reconciler, which then stops the room's floor
worker and its relay, disconnects its encoder and releases its reservation, so the room no longer
counts against `PROGRAM_INGEST_MAX_ROOMS`. A deleted event no longer authorizes new publishes.
A room the admin pages delete outright, alone or with its event, has its floor worker stopped
the same way.
These steps do not wait for the MediaMTX path list, so they also run while it is unavailable.

States: disabled, waiting, receiving (audio decoder starting), processing (PCM
progress observed), degraded (no supported audio, stalled decoder, missing STT
configuration, capacity/control failure), disconnected. Decoder/no-progress
detection defaults to 30 seconds (`PROGRAM_INGEST_STALL_SECS`). Silence with
continuing audio packets is not a stall. Worker restarts never restart YouTube.
The UI includes codec names, last connect/disconnect and credential expiry.
Logs include action/room ID or reconciliation failure only, never request bodies,
credentials, or upstream errors. Authentication failures are bounded to 10/IP/min
with a bounded process-local cache. Do not enable HTTP request-body/debug logging
on the media-auth route. The access-log filter redacts the hook key. Monitor
degraded/disconnected rooms and worker capacity.
While MediaMTX or the database stays unavailable, the 2 s reconciler logs
`program_ingest path_list_unavailable` / `program_ingest database_unavailable` once,
then an `ongoing` reminder every 5 minutes and a `recovered` line when it clears
(`portal/outage_log.py`, #964), instead of one line per retry.

## Synchronization

Program captions/TTS carry canonical segment IDs, a DB-backed room sequence,
STT-receive wall-clock timestamp, server send time, and an additional room delay
(0–120 seconds). This timestamp is a **receive-time estimate, not encoder PTS or
timecode**; current providers do not expose a common source timestamp. Translation
tasks preserve that metadata into both text and audio stages. The browser applies
remaining delay relative to server time so client clock skew does not add delay.
STT inference and saving are not delayed. Source sequence persists through worker
restarts. Late speech cannot be made earlier; failed/missing clips are skipped
after a bounded wait. Buffered updates are discarded on source/language changes.

Numbered floor and interpreter booth finals include two fields for reconnects.
`counter_id` is an opaque UUID for the room's floor counter or the booth's counter.
It survives interpreter handoffs, worker changes and portal restarts. Recreating
the room or booth starts a new counter, even if its path and database key are
reused. Compare `seq` within one counter.

`source_order_us` records the original final's publication order in Unix
microseconds. Every translation and speech bundle for that final keeps the
same value, so a delayed translation from an older counter can be recognized
even if it arrives first for that counter. Use this value only for ordering.
Presentation and YouTube synchronization still use the existing receive time.
The single portal process advances the value through clock ties or backward
steps. Ordering across restarts assumes a normally advancing system clock.

Before going live, send a visible clap plus spoken count to both destinations.
Compare YouTube video with VoxBento captions/speech, increase the **program
caption/TTS delay**, reload the listener, and repeat. The pre-existing room audio
delay controls original/interpreter audio independently. YouTube latency can drift
and differs by viewer/network; this is manual calibration, not frame-accurate sync.

## Verification / event rehearsal

- Unit/integration: `uv run pytest tests/test_program_ingest.py tests/test_program_sender.py tests/test_caption_aggregator.py tests/test_translation_pipeline.py`.
- Browser sender rehearsal: from a second owner device, Start the sender on a free
  floor and confirm captions; confirm Start is rejected while an encoder is live;
  confirm Stop frees the floor; pull the network briefly and confirm it reconnects.
- Native real-media transport: set `MEDIAMTX_TEST_BINARY` to a 1.18.2 binary and run
  `uv run pytest tests/test_program_ingest_media.py -v`. Requires FFmpeg with WHIP.
  It starts isolated local services, publishes generated audio, decodes PCM, and
  tests invalid/revoked credentials. It does not access a real event or cloud STT.
- Start two rooms with different tokens: attempt wrong-room, anonymous, duplicate,
  expired and revoked publishes; verify rejection and no credential leakage.
- Rehearse the exact encoder video+Opus profile, video-only degradation, encoder
  reconnect, portal restart, decoder/provider outage, translation-only and TTS
  listeners in at least two languages. Confirm other rooms and interpreters remain live.
- Calibrate with the sync cue. Confirm text precedes speech, captions persist in
  transcript export, and changing room/language cannot play an old buffered clip.
- With an **unlisted test YouTube broadcast**, deliberately stop VoxBento while
  keeping the independent encoder output running. Confirm YouTube remains live.
  This last external/encoder rehearsal is required before production sign-off;
  an automated local test cannot establish it.

Rollback: disable/revoke room ingest and click **Connect meeting** in the room's Room audio → From the online meeting panel,
then set the feature flag false. Keep the floor authentication boundary and
private ports; do not restore anonymous public floor publishing. Migration 025
supports downgrade, but back up first: downgrade removes program configuration
and sequence data.

### Interpreter floor monitoring

Program ingest rooms open the interpreter booth on **Room floor audio**. WHIP uses the room’s WHEP feed. RTMPS uses the MediaMTX HLS player at the browser-facing `MEDIAMTX_HLS_BASE` (default `/hls` through Caddy). For local development without Caddy, set it to `http://localhost:8888`. Reload an open booth after changing the room’s ingest transport.
