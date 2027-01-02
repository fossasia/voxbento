# VoxBento — Route Map

> All HTTP and WebSocket routes are now modularized in `portal/routers/` and `portal/websockets/`.
> Auth column: `user` = user_token cookie; `session` = session_token cookie; `open` = no auth required; `token/Bearer` = optional legacy token guard.

---

## Public / User-Facing Pages

| Method | Path | Auth | Template | Notes |
|---|---|---|---|---|
| GET | `/` | open | `home.html` | Landing page; no event or booth lists; navbar links personalised if logged in |
| GET | `/local` | open | `local.html` | VoxBento Local desktop console download page with client OS detection & release links |
| GET | `/sitemap.xml` | open | — | XML sitemap; canonical URLs use `PUBLIC_BASE_URL` (default `https://voxbento.com`), not request `Host`; trailing slashes stripped, path prefix preserved, URLs XML-escaped |
| GET | `/healthz` | open | — | JSON: `{ok, server, mediamtx_ok}` |
| GET | `/api/demo/live/config` | open | — | Home-page live demo settings from `live_demo_settings` (cached ~10 s): `{enabled, languages:[{code,name,voice}], max_targets, max_seconds, sample_rate, max_glossary, glossary:[{term,lang,translation}]}`, or only `{enabled:false}` when it is off; `no-store` (`portal/live_demo.py`) |
| GET | `/register` | open | `register.html` | If logged in, redirects to `?next=`, else `/admin/` (Admins) or `/workspace/` (everyone else) |
| POST | `/register` | open | `register.html` | Creates an unverified user and emails a verification link, which carries `?next=`; if `password` is set, `password_confirm` must match (422 otherwise) |
| GET | `/login` | open | `login.html` | If logged in, redirects to `?next=`, else `/admin/` (Admins) or `/workspace/` (everyone else) |
| POST | `/login` | open | `login.html` | Verifies bcrypt, sets `user_token` cookie → `next_url`, else `/admin/` (Admins) or `/workspace/` (everyone else); email verification, sign-in links and password reset land the same way (`signed_in_home`), and their emailed links keep `?next=` (a sign-in link whose `next` is `/oauth/authorize…` renders `magic_success.html` instead of redirecting) |
| GET | `/logout` | open | — | Deletes `user_token` cookie → `/` |
| POST | `/auth/reset/{token}` | password-reset token | `reset_password.html` on error | Redeems token, changes password and advances the account session cutoff atomically; closes previous booth sockets after commit and sets a fresh `user_token` |
| GET | `/account` | user | `account.html` | Account (#767): Profile (display name), Hosting events (Request access / Request sent / has access), Developer API (apply / pending / approved / rejected / suspended), Sign-in (change, set or remove password). Roles live on My events (`/workspace/`) |
| POST | `/account/profile` | user + same-origin | — | Changes `display_name` (whitespace collapsed, 1–200 chars, no control characters) → `/account?success=profile_saved`, or `?error=display_name` |
| POST | `/api/auth/set-password` | user | — | JSON `{password, current_password}`; `current_password` is required when the user already has a password (403 otherwise); min 8 chars |
| POST | `/api/auth/remove-password` | user | — | JSON `{password}`; verifies it, then clears `password_hash` so the user signs in with email links only |
| GET | `/account/hosting-request` | user | `account_hosting_request.html` | Hosting access request form (#768); redirects to `/account` for hosts, Admins and people with an open request |
| POST | `/account/hosting-request` | user + same-origin | `account_hosting_request.html` | Validates, saves `HostingRequest`, emails `HOSTING_REQUESTS_EMAIL` → `/account?success=hosting_request_sent`; 400 re-renders the form with errors |
| GET | `/join/{token}` | open | — | Validates invite token, sets `session_token` → booth or listener |

---

Signup protection: `POST /register` allows 20 attempts per resolved client IP
per minute (`REGISTRATION_REQUESTS_PER_MINUTE`); excess attempts return 429 with
`Retry-After: 60`. With `REGISTRATION_TURNSTILE_ENABLED=true`, a Cloudflare token
validated for the configured hostname and `register` action is required before
account/email side effects (403 if rejected, 503 if unavailable). The optional
widget and errors render in `register.html`; see `portal/registration_protection.py`
and `docs/registration-protection.md`. Other routes are unaffected.

User-token authentication checks the current active account and rejects JWTs
issued at or before `users.sessions_valid_after`. Password reset advances that
cutoff in the same transaction as the password change and token redemption.
It also invalidates outstanding magic sign-in links. Password and magic-link
sign-ins timestamp the credential read and bind the cutoff version, so an
in-flight sign-in cannot outlive a concurrent recovery. The interpreter lobby
and account-authenticated caption subscriptions enforce the same cutoff.
Booth connections retain JWT issuance time for the session reaper, not their
connection time. Hosting-invite password bypasses require a current user session;
matching the JWT subject alone is insufficient. A valid invitation or listener-code
credential remains usable alongside a revoked account cookie.

## Booth & Listener Pages

| Method | Path | Auth | Template | Notes |
|---|---|---|---|---|
| GET | `/interpreter/{event_slug}/{language_code}` | session or user | `interpreter_booth.html` | **Preferred URL**; resolves Jitsi URL, relay WHEP, mediamtx path |
| GET | `/interpreter/{booth_id}` | session or user | `interpreter_booth.html` | Legacy free-form booth ID; no event scope |
| GET | `/listener/{event_slug}` | current user session or valid listener join code | `listener-event.html` | Lists rooms/booths for event with WHEP URLs; optional `room` and `lang` query params preselect a room and language (kept through the join form); revoked user cookies fall back to the join form |
| GET | `/overlay/{event_slug}/{room_id}/{language_code}` | join code or current user session | `overlay.html` | Transparent OBS/vMix subtitle layer; booths, floor, and translation-only channels |
| GET | `/overlay/{event_slug}/{room_id}/{language_code}/session` | join code or current user session | JSON | Revalidates access/channel and issues a fresh caption token; no-store |

---

## REST API

| Method | Path | Auth | Returns | Notes |
|---|---|---|---|---|
| POST | `/api/auth/token` | `BOOTH_ACCESS_TOKEN` (body) | `{access_token, token_type}` | Issues a globally scoped legacy API JWT; production requires the credential |
| GET | `/api/booth/{booth_id}/state` | configured token/Bearer | booth state dict | Legacy; protected in production |
| GET | `/api/booth/{booth_id}/whip-url` | configured token/Bearer | `{whip_url, channel_id, booth_id}` | Layer-2 active-interpreter enforcement |
| POST | `/api/events/{event_slug}/booths` | configured token/Bearer | booth state + whip/whep URLs | Creates in-memory booth; returns 201; production protected |
| GET | `/api/events/{event_slug}/booths` | configured token/Bearer | `{event_slug, booths:[…]}` | Lists all in-memory booths for event; production protected |
| GET | `/api/events/{event_slug}/booths/{language_code}/state` | configured token/Bearer, or user/session with a role in the booth | booth state dict | 404 if booth not in memory; production protected |
| GET | `/api/events/{event_slug}/booths/{language_code}/whip-url` | configured token/Bearer | `{whip_url, channel_id, booth_id}` | Validates event ownership first; production protected |
| POST | `/api/events/{event_slug}/rooms/{room_id}/booths/{language_code}/transcription/start` / `stop` | configured token/Bearer, or user/session whose booth role can go live (cookie-only requests must be same-origin) | `{status, …}` | Booth page calls these when the interpreter goes live or off live. An interpreter can stop only while live or when nobody is live (checked against the session that joined the live participant) |
| GET | `/api/interpreter/status/{channel_id:path}` | open | `{channel_id, state, reachable}` | MediaMTX reachability (preflight check) |
| DELETE | `/api/events/{event_slug}/rooms/{room_id}/booths/{language_code}` | configured token/Bearer, or event owner/admin | 204 No Content | Deletes booth by integer internal `Room.id`; stops worker; production protected |
| DELETE | `/api/events/{event_slug}/eventyay-rooms/{eventyay_room_id}/booths/{language_code}` | configured token/Bearer, or event owner/admin | 204 No Content | Deletes booth by external string `Room.eventyay_room_id`; stops worker; production protected |
| POST | `/api/rooms/{room_id}/notices` | room/event coordinator, event owner, or Admin + CSRF + same-origin | `{updated, total, notice_ids, states}` | Stores and fans out a live coordinator notice across every authorized booth in the room on the server (booth-level coordinators are scoped to their assigned booths) |
| DELETE | `/api/rooms/{room_id}/notices` | room/event coordinator, event owner, or Admin + CSRF + same-origin | `{cleared, preserved, total, states}` | Clears active coordinator notices across authorized booths in the room; optional `notice_ids` map preserves newer replacements |

---

## OAuth API v1 event provisioning

`POST /api/v1/events/` requires `events:write` and current management access.
An existing slug outside the token's event scope returns 403 unless the active
user currently owns that event, so a client can retry an event it created.
Removed or demoted public-client owners and inactive accounts get 403 before any
event or membership changes. New-event creation checks and locks
the grant's original event; a deleted authorizing event returns 404. Active Admins
and trusted clients (`OAUTH_TRUSTED_CLIENT_IDS`) retain their management access.

`GET /api/v1/events/{event_slug}/rooms` accepts `events:read` or `rooms:read` and
returns the VoxBento `id` and nullable `eventyay_room_id` for each visible room.

`GET /api/v1/events/{event_slug}/rooms/{eventyay_room_id}` requires `rooms:read`
or `rooms:write` and returns the room with the settings `PUT` accepts.
`target_languages` includes both booth and caption languages. Send
`interpreter_only_languages` back with a saved room to keep booths without AI
captions. A `PUT` with `enable_translation: true` and `target_languages` restores
disabled targets in place except for those interpreter-only languages. `PUT` with
`room_id` links a room made in the portal that has no eventyay ID yet.

Saving a change to a room, its booths or its caption languages, or deleting an
event, queues a `room.*` or `event.deleted` webhook in the same transaction
(`portal/webhooks/room_changes.py`). It goes only to apps that hold a token for
that event.

`DELETE /api/v1/events/{event_slug}/rooms/{eventyay_room_id}` requires
`rooms:write` and current event-management access. It uses the shared
room-deletion helper to clear self-relay and incoming relay references and delete
dependent data. Publishing booths return 409; missing or foreign events/rooms
return 404; successful deletion returns 204.

`DELETE /api/v1/events/{event_slug}/rooms/{room_id}/booths/{language_code}`
requires `booths:write` and management access. It returns 409 for connected
ingest, a recorded WHIP publisher that MediaMTX has not confirmed ended, or
a deletion already in progress. An open microphone alone does not count as
publishing. An idle booth returns 200 after deletion.

The event, room and booth deletes, from the admin pages or this API, the guided
room setup and the v1 room update (`upsert_room`, for a language it drops) also
close each removed booth's sockets, stop its transcription worker and drop its
in-memory state.

`GET /api/v1/events/{event_slug}/attendance` requires `events:read` and event
ownership (or Admin / trusted client access). It merges saved
`interpreter_attendance` rows with `AttendanceTracker.live_visits`, supports `day`,
`tz`, `room_id`, `language_code`, `limit`/`offset`, and `format=json|csv` (UTF-8
BOM with formula-escaped cells), and returns `Cache-Control: no-store`.

## WebSocket Endpoints

| Path | Auth | Protocol |
|---|---|---|
| `/ws/booth/{booth_id}` | optional JWT via `?token=` + cookies (`session_token` or `user_token`) | See WebSocket Protocol in `REPOSITORY_CONTEXT.md` |
| `/ws/captions/{booth_id}` | optional JWT via `?token=` (always validated; user tokens must belong to an active account issued after its session cutoff); listener token, join code (cookie or `?code=`), or current user session required when event has `listener_join_code`; events without a join code retain public caption access with an anonymous connection cap | Receives `booth:state` (listener-safe live/lock status, sent on connect and on change), `caption`, and `translated_caption` messages; listener captions feed. Supports `{event_slug}-{room_id}-{language_code}` (`floor-{room_id}` allowed only in unauthenticated dev). Closes 1011 when the session lookup fails so clients can retry |
| `/ws/tts/{room_id}/{language_code}/{booth_id}` | A query JWT must authorize the subscription on its own. Without one, cookies grant access for an Admin, an account with any role in the event, an invite for this room in the source or target language, or a listener token matching the event and any specified room. Otherwise the event’s join code cookie can grant access. User tokens must pass the active account and session cutoff checks. Credentials are rechecked at most every 5 s during delivery. The first use of a code on each socket checks the shared attempt budget, even after session or invite access lapses. Throttling closes the socket with 1008 at admission or during delivery so the listener can retry. An invalid code closes it with 4003. Later checks compare the verified code to the current event code without using the budget. A failed DB check withholds the bundle. | Receives framed binary bundle messages (1-byte version `0x01`, 4-byte big-endian header length `L`, `L`-byte UTF-8 JSON header, optional 24 kHz 16-bit mono PCM payload) |
| `/ws/demo/live` | none; same-origin `Origin` required (else 403/4003); refused (close 1008) when the Admin or `LIVE_DEMO_ENABLED=false` switched it off; per-server session cap (close 1013), per-IP hourly budget by ASGI client address (close 1008), daily minutes cap (`daily_limit`, close 1008; a running try ends with `done` reason `daily_limit`) and time limit, all from `/admin/live-demo/` (env defaults until saved) | Home-page live demo on local models (faster-whisper → NLLB → Supertonic), or in room mode on a room's own speech, translation and voice services with its event's keys (the speech service's `run_stream` reads the audio through `AudioPipe`; nothing is saved to the room). Client sends JSON `start` `{source, targets (≤ admin limit), listen, names, glossary:[{term, lang (all or a target), translation}] (≤10)}`, then binary 16 kHz s16le mono frames (≤1 s each), optional `listen`, and `stop`. Server sends `status`, `ready`, `notice` (a speech service's status line), `partial`/`final` captions, `translation`, `audio` header followed by one binary 24 kHz PCM frame, `error`, and `done` before closing. If the final results time out, `done` adds `incomplete: true` and keeps the original `reason` and close code 1000. |

---

## Management Surfaces (`/workspace/*` and `/admin/*`)

`/workspace/*` is the canonical event-management surface for event owners. Room coordinators use `/mission-control/*`, which filters the operational view to their assigned rooms. `/admin/*` is reserved for Admins, apart from legacy room-scoped coordinator handlers retained for compatibility. All admin and workspace routes require a `user_token` with `is_admin=True`, or the appropriate `event_owner` / `room_coordinator` membership for scoped routes. The paths in the table below name the shared `/admin` handler routes; current event-management paths have explicit event-owner mappings formed by replacing `/admin` with `/workspace`. Likewise, the listed `/api/admin/providers/...` and `/api/admin/events/...` routes have explicit `/api/workspace/...` event-owner mappings. New admin routes are not exposed through the workspace unless they are added to that allowlist.

**Access checks (#757).** Routes use dependencies named after who they admit (Admins pass all of them):
`require_admin` (Admins only), `require_event_owner` (owners of the event in the path),
`require_owner_or_coordinator` (owners, or coordinators of the room in the path) and
`require_room_event_access` (floor transcription: owners and coordinators of the room).
Every change to an event, its rooms, booths, members, invite links, keys and settings, and the
setup, keys and members pages, use `require_event_owner`; coordinators keep read-only room and
booth pages, transcripts, Mission Control and floor transcription. A Room coordinator given per
event coordinates every room of it; given per booth, that booth's room. Role assignments are
checked with `portal.roles.assignment_error` before anything is created; a refused one redirects
with `?error=invalid_role&role=…` and the page explains why.

`/workspace/` itself is **My events** (#766): its own route, open to every signed-in user, not mapped onto the admin dashboard. Legacy organizer requests to `/admin/` still redirect there. Legacy organizer requests to allowlisted event-management paths under `/admin/events...`, `/admin/setup...`, or their management API equivalents receive a `307` redirect to the matching workspace URL. The redirect preserves the HTTP method and query string. System-only and unknown routes, including `/admin/users/`, `/admin/developer-accounts`, and `/admin/login`, have no workspace equivalent. OAuth routes under `/oauth/*` are unchanged. General workspace entry points such as the dashboard and setup require ownership of at least one event; routes containing `{event_id}` require ownership of that specific event.

| Method | Path | Template | Notes |
|---|---|---|---|
| GET | `/admin/login` | — | `303` → `/login?next=/admin/` (admins use the shared sign-in page) |
| GET | `/admin/logout` | — | Deletes session cookies → `/login` |
| GET | `/admin/` | `admin/dashboard.html` | System-wide events for Admins |
| GET | `/workspace/` | `admin/my_events.html` | **My events** (#766): every event the user has a role in, once per event, with roles in plain language and Manage event / Open Mission Control / Enter booth buttons; New event for hosting access and Admins; `303` → `/login?next=/workspace/` when signed out |
| GET | `/admin/events/` | `admin/event_list.html` | Search by event slug or display name with `?search=`; blank queries show all events; `%` and `_` are literal; pagination URL-encodes the term and clamps out-of-range pages |
| POST | `/admin/events/` | — | Creates event (slug + display_name) |
| GET | `/admin/events/{event_id}/` | `admin/event_detail.html` | Event + rooms + booths |
| GET | `/admin/events/{event_id}/caption-overlays/` | `admin/caption_overlays.html` | Owner-only caption preview, appearance and OBS/vMix URLs; canonical `/workspace` mapping; no-store; linked from event quick actions |
| POST | `/admin/events/{event_id}/apps/{client_id}/disconnect` | redirect | Owner-only: ends a connected OAuth app's access to the event and sends it `connection.revoked`; canonical `/workspace` mapping |
| GET | `/admin/events/{event_id}/attendance/` | `admin/attendance.html` | Owner-only interpreter attendance (#1215): join/leave, time in booth, interpreting time; `day`/`booth` filters, days in the `vb_tz` cookie's time zone; canonical `/workspace` mapping; no-store |
| GET | `/admin/events/{event_id}/attendance/export` | CSV | Owner-only per-visit CSV (UTC) honouring the same filters; formula cells neutralized |
| GET | `/admin/events/{event_id}/usage/` | `admin/usage.html` | Owner-only usage (#1166): transcription, translation, AI voice and listening totals per room and provider, saved plus not yet saved; `start`/`end` UTC days; canonical `/workspace` mapping; no-store |
| GET | `/admin/events/{event_id}/usage/export` | CSV | Owner-only usage CSV, one row per UTC day, room, service, provider, model and language, honouring the same dates; formula cells neutralized |
| GET | `/admin/events/{event_id}/api-settings/` | `admin/api_settings.html` | View encrypted API keys |
| POST | `/admin/events/{event_id}/api-settings` | — | Update transcription API keys (Fernet-encrypted) |
| POST | `/admin/events/{event_id}/delete` | — | Cascade-deletes event |
| GET | `/admin/events/{event_id}/rooms/` | `admin/room_list.html` | Supports optional `search` query parameter to filter rooms server-side against `Room.display_name` (case-insensitive `ilike` match with SQL wildcard escaping for `%`, `_`, and `\\`). |
| POST | `/admin/events/{event_id}/rooms/` | — | Creates room; auto-generates Jitsi URL |
| GET/POST | `/admin/events/{event_id}/rooms/new` | `admin/room_setup.html` | Guided room creation: spoken/listener languages, interpreter/AI delivery, captions and voice; owner-only, POST requires same origin; `?from=setup` returns to the Rooms & languages wizard step |
| GET/POST | `/admin/events/{event_id}/rooms/{room_id}/setup` | `admin/room_setup.html` | Owner-only edit of the same room plan; POST requires same origin and checks room/event scope; preserves live booths and explicitly retained same-language booths |
| GET/POST | `/admin/events/{event_id}/setup/rooms` | `admin/wizard_rooms.html` | Rooms & languages step; GET links to guided room creation, legacy POST still creates a room |
| GET/POST | `/admin/events/{event_id}/setup/booths` | — | Legacy GET redirects to Rooms & languages; legacy POST still creates a booth in this event and redirects there |
| GET | `/admin/events/{event_id}/rooms/{room_id}/` | `admin/room_detail.html` | Room + booths |
| GET | `/admin/events/by-slug/{event_slug}/rooms/{room_id}/`, `…/rooms/by-eventyay/{eventyay_room_id}/` | — | Redirects a room link by event slug or display name (also under `/workspace`). The handler checks access after the lookup, since the event is only known then: Admins and event owners go to the room page in the link's namespace; room coordinators go to the `/admin` room page, or to Mission Control from a `/workspace` link. Signed out gets 403 (a browser goes to `/login`); anyone else gets the same 403 for real, deleted and unknown events (#1476). |
| POST | `/admin/events/{event_id}/rooms/{room_id}/edit` | — | Updates jitsi_url + relay_booth_id |
| GET | `/admin/events/{event_id}/ai-vocabulary/` | `admin/event_vocabulary.html` | Event owner or Admin, also under `/workspace`. Lists only event terms |
| POST | `/admin/events/{event_id}/ai-vocabulary/upload` | — | Owner or Admin + CSRF. Append or replace event terms from CSV |
| GET | `/admin/events/{event_id}/ai-vocabulary/export` | — | Owner or Admin. Export event terms as CSV |
| POST | `/admin/events/{event_id}/ai-vocabulary/delete` | — | Owner or Admin + CSRF. Delete one or all event terms, retaining room and booth entries |
| POST | `/admin/events/{event_id}/rooms/{room_id}/ai-vocabulary/upload` | — | Upload CSV glossary entries for room AI interpretation |
| GET | `/admin/events/{event_id}/rooms/{room_id}/ai-vocabulary/export` | — | Export room AI interpretation glossary as CSV |
| POST | `/admin/events/{event_id}/rooms/{room_id}/ai-vocabulary/delete` | — | Delete specific entry or clear all room glossary entries |
| POST | `/admin/events/{event_id}/rooms/{room_id}/delete` | — | Deletes room and dependent data only if room belongs to path event; 404 on missing/mismatched room |
| GET | `/admin/events/{event_id}/rooms/{room_id}/booths/` | `admin/booth_list.html` | — |
| POST | `/admin/events/{event_id}/rooms/{room_id}/booths/` | — | Creates DBBooth |
| GET | `/admin/events/{event_id}/rooms/{room_id}/booths/{booth_id}/` | `admin/booth_detail.html` | DB + live state, tokens, members |
| POST | `…/booths/{booth_id}/members/` | — | Upserts `BoothMembership` by email + role |
| POST | `…/booths/{booth_id}/members/{membership_id}/delete` | — | Removes membership |
| POST | `…/booths/{booth_id}/delete` | — | Deletes DBBooth (cascade) |
| POST | `…/booths/{booth_id}/transcription-settings` | — | Updates provider/model; starts/stops worker |
| POST | `…/booths/{booth_id}/tokens/` | — | Creates InviteToken with optional expiry |
| POST | `…/booths/{booth_id}/tokens/{token_id}/revoke` | — | Marks token as used (revokes) |
| POST | `…/booths/{booth_id}/edit` | — | Updates language name/code; a code change returns 409 while the booth has participants, Go Live on or a worker |
| GET | `/admin/events/{event_id}/members/` | `admin/event_members.html` | EventMembership list |
| POST | `/admin/events/{event_id}/members/` | — | Upserts EventMembership by email + role |
| POST | `/admin/events/{event_id}/members/{membership_id}/delete` | — | Removes EventMembership |
| GET | `/admin/users/` | `admin/user_list.html` | Users (#765): `search` (name or email), `show` (`all`, `admins`, `hosting`, `deactivated`, `unverified`), sortable User/Joined (`sort_by`/`sort_order`, default `created_at` desc), pagination; on/off switches for Hosting access, Admin and Active per row (`static/js/admin-users.js`) |
| GET | `/admin/users/{user_id}/` | `admin/user_detail.html` | User page (#765): Platform access (hosting, Admin), Roles in events (read-only; owners manage them), Events owned, Account facts, Danger zone |
| POST | `/admin/users/{user_id}/access` | — | Same-origin; form `field` (`hosting`/`admin`/`active`/`verified`) + `value` (`true`/`false`). JSON `{ok, field, value, message}` when `Accept: application/json`, else `303` back with `?notice=`/`?error=`. Rules in `portal/user_admin.py`: no changing your own Admin or Active status, at least one active Admin always remains, hosting only for active accounts that are set up, Admins always host |
| POST | `/admin/users/{user_id}/toggle-active` | — | Older form endpoint; same-origin; flips Active through the same rules |
| POST | `/admin/users/{user_id}/toggle-admin` | — | Older form endpoint; same-origin; flips Admin through the same rules |
| POST | `/admin/users/{user_id}/delete` | — | Same-origin; `confirm_email` must equal the account's email; never your own account or the last active Admin; deletes the user and all their roles |
| GET | `/admin/emails/` | `admin/emails.html` | Admin-only template registry and redacted delivery history |
| GET | `/admin/emails/{key}/` | `admin/email_template.html` | Admin-only draft editor, safe preview and test-send controls |
| POST | `/admin/emails/{key}/draft` | — | Admin + same-origin; validates allowed placeholders and saves a draft |
| POST | `/admin/emails/{key}/publish` | — | Admin + same-origin; publishes the draft and records a revision |
| POST | `/admin/emails/{key}/test` | — | Admin + same-origin; queues a safe example message to the signed-in Admin |
| GET | `/admin/translation-models/` | `admin/translation_models.html` | Admin-only (#1191); offered built-in models (`LOCAL_TRANSLATION_MODELS`) then the other registry models, with size, languages, licence and download status (`portal/routers/translation_models.py`). Its **Translation health** section (#1194) shows each engine's running/waiting calls, per-model counts and p50/p95 start lag and inference time over the last 5 minutes (`portal/translations/metrics.py`), and the built-in models in memory |
| POST | `/admin/translation-models/download` | — | Admin + CSRF; form `model` must be offered (else `404`); starts the download in the background and redirects `303` to the page |
| GET | `/admin/live-demo/` | `admin/live_demo.html` | Admin-only settings for the home-page live demo: on/off, voice, AI engines (built-in models or independent provider/model settings and encrypted write-only keys), speech model, limits including demo minutes per day, site glossary; shows visitors using it now, today's minutes, whether models are loaded and why configured services cannot run the demo |
| POST | `/admin/live-demo/` | — | Admin + same-origin; validates ranges, every glossary line and provider/model choices, saves the `live_demo_settings` row and replaces the cached settings; 400 re-renders with the error |
| POST | `/admin/live-demo/warm-up` | — | Admin + same-origin; loads (first time: downloads) the demo's models in a background task |
| GET | `/admin/hosting-access/` | `admin/hosting_access.html` | "People with access" tab: hosts and pending hosting invitations, events owned, Remove access / Cancel invitation (#768) |
| GET | `/admin/hosting-access/requests/` | `admin/hosting_access.html` | "Requests" tab: open hosting requests, newest first |
| POST | `/admin/hosting-access/requests/{request_id}/grant` | — | Same-origin; sets `can_host`, closes request as `granted`, emails the person |
| POST | `/admin/hosting-access/requests/{request_id}/decline` | — | Same-origin; `reason` required (≤1000 chars), closes request as `declined`, emails the reason |

---

## Route Ownership

| Module | Owns |
|---|---|
| `portal/routers/public.py` | Home page, sitemap, health check, registration |
| `portal/routers/auth.py` | Login, logout, invite-token validation, and user profile page |
| `portal/routers/interpreter.py` | Booth UI route |
| `portal/routers/listener.py` | WHEP listener UI route |
| `portal/routers/api.py` | Booth state REST API, WHIP URL generation |
| `portal/routers/admin.py` | Shared event-management handlers and system-admin routes |
| `portal/routers/meeting_analysis.py` | Room meeting reports page, report generation, Markdown download and status API |
| `portal/room_setup.py` | Room plan parsing, available AI services, booth/translation-language reconciliation, and room summaries; uses existing tables |
| `portal/workspace_routing.py` | `/workspace` handler mapping, legacy organizer redirects, and template URL context |
| `portal/routers/webhooks.py` | Webhook subscription management API and available events |
| `portal/websockets/manager.py` | `ws_booth` and `ws_captions` endpoints |
| `portal/websockets/handlers.py` | Specific `_handle_*` logic for WS messages |
| `fastapi_app.py` | Application lifespan, router include aggregation |

## Program ingest routes (#690)

- `POST /internal/media-auth`: private MediaMTX callback only, blocked by Caddy;
  requires the shared `MEDIAMTX_AUTH_HOOK_SECRET`, then checks canonical floor
  identity, source mode, digest, expiry, capacity and per-IP failure rate.
  Interpreter booth paths require a single-use ticket from
  `booth:request-publish-ticket` (WebRTC only, same per-IP throttle, #783).
- `GET/POST /workspace/events/{event_id}/rooms/{room_id}/program-ingest`:
  event-owner controls/status, mapped to shared `/admin/...` handlers. No-store;
  rotate/enable responses reveal a new token once. POST supports enable, rotate,
  revoke, disable and sync. Revoke returns 202 with `cleanup_pending` when the
  credential is invalidated but MediaMTX cleanup must be retried.
  `portal/routers/program_ingest.py` owns both routes.
- `POST/DELETE /workspace/events/{event_id}/rooms/{room_id}/program-sender`:
  event-owner, origin-checked browser sender session mint/release. `sync_offset_ms`
  is optional; omitted keeps the room's saved sync delay.
- `GET /workspace/events/{event_id}/rooms/{room_id}/sender/`: event-owner standalone
  sender page (`admin/program_sender.html`, `program-sender.js`), no-store. Both
  sender routes map to shared `/admin/...` handlers.
- Existing floor-bot start/stop returns 409 while program ingest owns the room.

## Program relay routes (#749)

- `POST .../program-ingest` also accepts `mode` (`whip` | `rtmps` | `rtmps_relay`) on enable
  (`rtmps`, #1087: VoxBento as an extra RTMPS destination, no relay; 409 until the operator
  enables RTMPS ingest). Enable/rotate responses in either RTMPS mode add `stream_key`
  (`floor?key=<secret>`). Status adds `mode`, `rtmps_available`, `relay_available`,
  `relay_service_down` (last relay-service call failed), `rtmps_server` (empty while RTMPS
  ingest is off), write-only `destination`
  (`configured`, `server_url`, `updated_at`) and `health.{ingest,relay,processing}`.
- `PUT/DELETE /workspace/events/{event_id}/rooms/{room_id}/program-relay`: event-owner,
  origin-checked. PUT `{server_url?, stream_key}` (server defaults to YouTube's primary RTMPS
  ingest; a full `<server>/<key>` URL in `stream_key` is split; YouTube's `rtmp://a|b.rtmp.youtube.com`
  is rewritten to its RTMPS host) validates RTMPS + allow-listed host and
  stores the key encrypted (422 invalid, 409 relay disabled). DELETE clears it and stops
  the relay (202 + `cleanup_pending` if the relay service is unreachable).
- `/internal/media-auth` accepts `protocol: rtmp` only for `rtmps` and relay-mode rooms with
  query exactly `key=<secret>` (never a browser-sender session secret); WHIP is refused for
  both RTMPS modes, and publishes for soft-deleted events are refused.
- `program-relay` service (private, `Authorization: Bearer $PROGRAM_RELAY_CONTROL_SECRET`):
  `GET /relays`, `PUT /relays/{room_id}` `{source, destination, fingerprint}`,
  `DELETE /relays/{room_id}`, unauthenticated `GET /healthz`.

## Sign in with YouTube routes (#1087)

`portal/routers/youtube.py`; see `docs/youtube-connect.md`. Event-owner
(`require_event_owner`), `Cache-Control: no-store`, 404 while
`YOUTUBE_OAUTH_CLIENT_ID`/`_SECRET` are unset (except the status route, which
returns `available: false`). PUT/DELETE are origin-checked and require
the admin CSRF token (`require_admin_csrf`, `X-CSRF-Token`).

- `GET /workspace/events/{event_id}/youtube`: `{available, connected, channel_title,
  channel_id, connected_at, last_error}`. `DELETE` revokes the refresh token at Google
  (unless another event uses the same channel), deletes the connection and clears every
  room's broadcast.
- `GET /workspace/events/{event_id}/youtube/connect?room_id=N`: sets the signed
  `vb_yt_oauth` cookie (nonce, PKCE verifier, event, room, user; HttpOnly, SameSite=Lax,
  path `/youtube/oauth`, 10 min) and 303s to Google.
- `GET /youtube/oauth/callback` (not a workspace route; `/oauth/` keeps `code=` out of the
  access log): 400 bad/expired cookie or state mismatch, 403 different signed-in user or no
  ownership; otherwise stores the encrypted refresh token and 303s to the room page with
  `?youtube=connected|cancelled|error|no-channel#audio`. A different channel than before
  clears every room's broadcast and the relay destination filled in from it. Link,
  reconnect and disconnect are serialized per event.
- `GET /workspace/events/{event_id}/youtube/broadcasts`: active + upcoming broadcasts, live
  first; 409 `{detail, last_error}` when access was revoked.
- `PUT/DELETE /workspace/events/{event_id}/rooms/{room_id}/youtube/broadcast`: PUT
  `{broadcast}` (link or id) links the room and, in relay mode, stores the bound stream's
  ingest address and key as the relay destination; 422 bad link / not on the channel / no
  bound stream, 409 sign in again, 502 YouTube unavailable. The key is never returned.
  DELETE unlinks, turns YouTube captions off and keeps the relay destination.
- `PUT /workspace/events/{event_id}/rooms/{room_id}/youtube/captions` (plan 006): `{language}`
  (`null`, `"floor"` or an enabled translation code). Sets the broadcast up for posted captions
  (`liveBroadcasts.update`, only before it is live), fetches the caption address and starts
  `portal/youtube_captions.py`; saves `rooms.youtube_captions_language` only on success.
  409 no connection / no broadcast / ultra-low latency / ended / already live / sign in again,
  422 language that would never post, 502 YouTube unavailable. The caption URL is never returned.
  `portal/youtube_caption_sync.py` restores and stops delivery in the background (every 30 s).
- `GET .../program-ingest` adds `youtube` (`broadcast_id`, `title`, `life_cycle_status`,
  `stream_status`, `health`, `latency_preference`, `checked_at`, `captions` = `{language,
  state, reason, last_ok_at, choices}`, or `{error}`) when the room has a linked broadcast on
  a connected channel; cached 60 s per room (captions are live), five minutes after a quota or
  rate-limit error.

## Meeting report routes (#1080)

- `GET /workspace/events/{event_id}/rooms/{room_id}/analysis/`: owners and room
  coordinators; lists the room's reports (no-store). Also marks reports left
  in progress for 30 minutes as failed.
- `POST /workspace/events/{event_id}/rooms/{room_id}/analysis/`: event owners,
  origin-checked. Form `session` (`{channel}:{first segment id}`, one of the
  channel's sessions as listed on the page), or `channel` alone for its latest
  session; `channel` is `floor` or a booth language code with stored segments. Optional `language`: write the report
  from the session's translation into that language (`transcript_translations`). Redirects with
  `?error=disabled|busy|channel|language`; one report per room is written at a time, in a tracked background task.
  Events with `meeting_analysis_auto` also get reports when a channel's captions stop (no route; `portal/meeting_analysis/auto.py`).
  `GET /mission-control/{event_slug}/` passes each enabled room's reports URL in `data-config`. Mission Control and the workspace room embed its role-scoped panel with `?panel=1`.
- `GET /workspace/events/{event_id}/rooms/{room_id}/analysis/{report_id}/`:
  owners and coordinators; one report with Summary and Transcript tabs. The
  transcript shows the segments of the report's session up to `covered_until`.
- `GET /workspace/events/{event_id}/rooms/{room_id}/analysis/{report_id}.md`:
  owners and coordinators; Markdown download of a finished report.
- `GET /api/workspace/events/{event_id}/rooms/{room_id}/analysis/{report_id}`:
  `{id, status, error}` for the page's polling. All five map to shared
  `/admin/...` handlers in `portal/routers/meeting_analysis.py`.

## Meeting source routes (#747)

- `GET/POST /workspace/events/{event_id}/rooms/{room_id}/meeting-source`:
  event-owner status and controls, mapped to shared `/admin/...` handlers in
  `portal/routers/meeting_source.py`. POST `{action: connect|disconnect,
  meeting_url?, confirm_source_change?}`. Connect returns 422 for an invalid URL,
  409 `{code: source_conflict}` while program ingest owns the floor (retry with
  `confirm_source_change: true`), and 502 when the floor-bot service is
  unreachable. Disconnect returns 202 with `cleanup_pending` if the agent stop
  must be retried. Responses never include the meeting URL.
- `POST /api/rooms/{room_id}/floor-transcription/start|stop` and
  `GET .../status` (room coordinators and owners) delegate to the same managed
  lifecycle. Start no longer launches the transcription worker directly; the
  reconcile loop starts it once audio arrives. Stop returns 202 with
  `cleanup_pending` when the agent could not be confirmed stopped. Status keeps
  the legacy `running`, `stage` and `bot_reachable` fields with their original
  meaning: `stage` is the raw floor-bot stage (`launching`, `in_meeting`, `dead`, …;
  `unknown` when the service is unreachable); the managed lifecycle is in `state`.
- `GET /api/rooms/{room_id}/translation-health` (room coordinators and owners, #1194)
  returns `{state, translated, failed, stale, window_seconds, complete}` for the room's
  translations over the last 5 minutes. `state` is `idle`, `healthy`, `lagging` (a
  segment was dropped as stale, or p95 start lag is at least half of
  `TRANSLATION_MAX_LAG_SECONDS`) or `failing` (at least 2 failures, and at least half
  of all outcomes). Mission Control polls it for rooms that translate. `complete` is false while the
  latest 100,000 outcomes no longer cover the whole window.

`POST /oauth/token` accepts an optional `event` slug for the authorization-code
grant. A mismatch is rejected before code consumption or membership grants.
Successful code and refresh responses include `event`. Clients must send the
event retained by their server to enable this check; omission preserves legacy
behavior. See `website/docs/api/authentication.mdx` for integration rollout.

`POST /login` requires verified email and uses the `login` rate-limit bucket:
10 attempts per normalized email per hour. There is no separate admin sign-in form.

`POST /api/auth/magic-link` and `POST /api/auth/forgot-password` send email, so they
are limited twice: 5 requests per normalized email per hour, and 30 requests per
client IP per 10 minutes (`magic_link_ip` / `forgot_password_ip` buckets, one per
route). Going over the IP limit returns 429 with `Retry-After`.

## OAuth Routes (#980)

- `GET /oauth/authorize` offers eligible permissions or a 403 with account recovery. `require_all_scopes=true` requires all requested scopes on GET and on consent POST. Rejected requests do not create events.
- `POST /oauth/token`: exchanges authorization code for access and refresh tokens. Validates client, PKCE verifier, and enforces `auth_code.is_expired` with portable UTC timezone normalization.
- Protected API endpoints (`portal/routers/api_v1.py`) use `require_oauth_scope`, verifying client active status, scope membership, and `oauth_token.is_expired` boundary.
