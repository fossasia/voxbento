"""Real Chromium test for the interpreter active/backup switch (#1378).

Run: uv run --with playwright python -m playwright install chromium
     PYTHONPATH=. uv run --with playwright python tests/interpreter_handoff_browser_smoke.py
Optional HANDOFF_ARTIFACT_DIR saves screenshots and a browser recording.

Four booth tabs join one booth: interpreters A (active), B (backup) and C
(passive), and a room coordinator. The coordinator sends ``booth:set-active``
for B, then B hands the mic back with the booth's own buttons (PASS MIC in B,
TAKE OVER in A). After each switch every tab is checked against the
one-active-publisher invariant.

Stubbed: MediaMTX (WHIP and WHEP), the ingest status endpoint and the
transcription start/stop calls. Everything else is the real app: the booth page,
the booth WebSocket, roles and publish tickets.

The WHIP stub answers the tab's real SDP offer and redeems the Bearer ticket
for the path in the request URL with the portal's own ``redeem_ticket`` and
``still_entitled``, so single-use and path binding are checked for real. Like
MediaMTX on a booth path (``overridePublisher: yes`` in ``mediamtx.yml``), it
accepts a new publisher and kicks the one that was there, and keeps each session
open until its tab sends DELETE or it is kicked. Because the kick would hide an
old tab that never lets go, the test also checks that A sends its DELETE.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import socket
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

os.environ.setdefault("API_KEY_ENCRYPTION_KEY", "handoff-smoke-test-encryption-key-32-chars")
os.environ.setdefault("SECRET_KEY", "handoff-smoke-test-jwt-key-for-isolated-tests")

import uvicorn
import yaml
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

import portal.utils as portal_utils
from fastapi_app import app
from portal.auth import create_participant_token
from portal.booth_identity import booth_id_to_mediamtx_path, make_booth_id
from portal.booth_publish import _key as _ticket_key
from portal.booth_publish import _tickets, redeem_ticket, still_entitled
from portal.config import settings
from portal.database import configure, create_booth, create_event, create_room, dispose, get_session, init_db
from portal.globals import booths

TIMEOUT = 15.0

# Records everything the assertions need, without changing what the page does.
INIT_SCRIPT = """
(() => {
  window.__frames = [];
  window.__socks = [];
  window.__pcs = [];
  const NativeWS = window.WebSocket;
  window.WebSocket = class extends NativeWS {
    constructor(url, protocols) {
      super(url, protocols);
      if (!String(url).includes('/ws/booth/')) return;
      window.__socks.push(this);
      const send = this.send.bind(this);
      this.send = (data) => { window.__frames.push({ dir: 'out', data }); return send(data); };
      this.addEventListener('message', (e) => window.__frames.push({ dir: 'in', data: e.data }));
    }
  };
  const NativePC = window.RTCPeerConnection;
  window.RTCPeerConnection = class extends NativePC {
    constructor(...args) { super(...args); window.__pcs.push(this); }
    close() { this.__closed = true; super.close(); }
  };
  const ids = new WeakMap();
  let next = 0;
  const idOf = (o) => { if (!ids.has(o)) ids.set(o, ++next); return ids.get(o); };
  window.__audioEdges = [];
  window.__audioKinds = {};
  const connect = AudioNode.prototype.connect;
  AudioNode.prototype.connect = function (dest, ...rest) {
    window.__audioKinds[idOf(this)] = this.constructor.name;
    const isDest = typeof AudioDestinationNode !== 'undefined' && dest instanceof AudioDestinationNode;
    window.__audioKinds[idOf(dest)] = isDest ? 'destination' : dest.constructor.name;
    window.__audioEdges.push([idOf(this), idOf(dest)]);
    return connect.call(this, dest, ...rest);
  };
  window.__micTracks = [];
  // Not every frame has navigator.mediaDevices (an about:blank iframe, for one).
  if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
    const getUserMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async (constraints) => {
      const stream = await getUserMedia(constraints);
      stream.getAudioTracks().forEach((track) => window.__micTracks.push(track));
      return stream;
    };
  }
  // The most active participant tiles this page ever showed at once. The booth redraws the
  // whole list in one task and observers run after it, so every finished render is seen.
  window.__maxActiveTiles = 0;
  new MutationObserver(() => {
    const shown = document.querySelectorAll('.participant-tile.active').length;
    if (shown > window.__maxActiveTiles) window.__maxActiveTiles = shown;
  }).observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ['class'] });
})();
"""

ANSWERER_SCRIPT = """
async (offerSdp) => {
  window.__answerers = window.__answerers || [];
  const pc = new RTCPeerConnection({ iceServers: [] });
  // push() returns the new length, so take the index here, before any await lets another offer append.
  const index = window.__answerers.push(pc) - 1;
  await pc.setRemoteDescription({ type: 'offer', sdp: offerSdp });
  const answer = await pc.createAnswer();
  await pc.setLocalDescription(answer);
  return { sdp: pc.localDescription.sdp, index };
}
"""

CLOSE_ANSWERER_SCRIPT = "(index) => window.__answerers[index].close()"


def whip_target(url: str) -> tuple[str, str]:
    """The MediaMTX path and the resource id a WHIP request addresses.

    The page posts to ``/<path with / written as %2F>/whip``. The resource URL the stub
    returns, which the page later sends DELETE to, is ``/<path>/whip/<id>``.
    """
    path = unquote(urlparse(url).path.strip("/"))
    head, _, tail = path.partition("/whip")
    return head, tail.lstrip("/")


class FakeMediaMTXApi:
    """Stands in for MediaMTX's Control API and records how the portal configures each path.

    The booth page asks the portal to create its path with ``_ensure_mediamtx_path``. A path made that
    way takes precedence over ``mediamtx.yml``, so its settings are the ones production really uses.
    """

    def __init__(self) -> None:
        self.paths: dict[str, dict] = {}

    async def get(self, url: str, **_kwargs):  # the reachability check
        return SimpleNamespace(status_code=200, text="{}")

    async def post(self, url: str, json: dict | None = None, **_kwargs):
        self.paths[url.rsplit("/v3/config/paths/add/", 1)[-1]] = json or {}
        return SimpleNamespace(status_code=200, text="")

    async def patch(self, url: str, json: dict | None = None, **_kwargs):
        self.paths[url.rsplit("/v3/config/paths/patch/", 1)[-1]] = json or {}
        return SimpleNamespace(status_code=200, text="")


def override_publisher(path: str, control_api: FakeMediaMTXApi) -> bool:
    """Whether MediaMTX lets a new publisher on ``path`` kick the current one.

    A path the portal configured through the Control API wins; otherwise ``mediamtx.yml`` decides:
    an exact path entry, then the first matching ``~regex`` entry, then ``pathDefaults``.
    """
    if "overridePublisher" in control_api.paths.get(path, {}):
        return bool(control_api.paths[path]["overridePublisher"])
    config = yaml.safe_load((Path(__file__).resolve().parents[1] / "mediamtx.yml").read_text())
    entries = config.get("paths") or {}
    matches = [entries[path]] if path in entries else []
    matches += [conf for name, conf in entries.items() if name.startswith("~") and re.search(name[1:], path)]
    for conf in matches:
        if conf and "overridePublisher" in conf:
            return bool(conf["overridePublisher"])
    return bool((config.get("pathDefaults") or {}).get("overridePublisher", True))


class Tab:
    """One booth tab: a page plus helpers over its recorded WebSocket frames."""

    def __init__(self, name: str, page) -> None:
        self.name = name
        self.page = page
        self.participant_id: str | None = None
        self.errors: list[str] = []
        self.whip: list[dict] = []
        self.failed_requests: list[str] = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on(
            "response",
            lambda r: self.failed_requests.append(f"{r.status} {r.url}") if r.status >= 400 else None,
        )

    async def raw(self) -> list[dict]:
        return await self.page.evaluate("window.__frames")

    async def mark(self) -> int:
        return len(await self.raw())

    async def frames(self, direction: str, kind: str, since: int = 0) -> list[dict]:
        found = []
        for frame in (await self.raw())[since:]:
            if frame["dir"] != direction:
                continue
            try:
                data = json.loads(frame["data"])
            except ValueError:
                continue
            if data.get("type") == kind:
                found.append(data)
        return found

    async def send(self, message: dict) -> None:
        await self.page.evaluate("(m) => window.__socks.at(-1).send(JSON.stringify(m))", message)

    async def state(self) -> dict | None:
        """The newest booth state this tab received, from booth:state or booth:joined."""
        latest = None
        for frame in await self.raw():
            if frame["dir"] != "in":
                continue
            try:
                data = json.loads(frame["data"])
            except ValueError:
                continue
            if data.get("type") in {"booth:state", "booth:joined"} and data.get("state"):
                latest = data["state"]
        return latest

    async def live_publishers(self) -> int:
        """Open peer connections that carry a local audio track, i.e. a WHIP publish."""
        return await self.page.evaluate(
            "window.__pcs.filter((pc) => !pc.__closed && pc.getSenders().some((s) => s.track)).length"
        )

    async def max_active_tiles(self) -> int:
        """The most tiles this tab ever marked active at the same time, transitions included."""
        return await self.page.evaluate("window.__maxActiveTiles")

    def accepted_whip(self) -> list[dict]:
        """WHIP posts the stub answered with a session, leaving out refused ones."""
        return [entry for entry in self.whip if entry["status"] == 201]

    async def mic_capture_state(self) -> dict:
        """Microphone tracks this tab captured: how many, and how many still deliver audio."""
        return await self.page.evaluate(
            """() => ({
              total: window.__micTracks.length,
              delivering: window.__micTracks.filter((t) => t.readyState === 'live' && t.enabled).length,
            })"""
        )

    async def mic_source_count(self) -> int:
        """Microphone source nodes this tab created, so the speaker check is not vacuous."""
        kinds = await self.page.evaluate("window.__audioKinds")
        return sum(1 for kind in kinds.values() if kind == "MediaStreamAudioSourceNode")

    async def mic_reaches_speakers(self) -> bool:
        """True if any microphone source node is wired, directly or not, to AudioContext.destination."""
        edges = await self.page.evaluate("window.__audioEdges")
        kinds = await self.page.evaluate("window.__audioKinds")
        targets: dict[int, set[int]] = {}
        for src, dst in edges:
            targets.setdefault(src, set()).add(dst)
        pending = [int(i) for i, kind in kinds.items() if kind == "MediaStreamAudioSourceNode"]
        seen = set(pending)
        while pending:
            for nxt in targets.get(pending.pop(), ()):
                if kinds.get(str(nxt)) == "destination":
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    pending.append(nxt)
        return False


async def wait_for(description: str, check, timeout: float = TIMEOUT):
    deadline = time.monotonic() + timeout
    while True:
        result = await check()
        if result:
            return result
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting for: {description}")
        await asyncio.sleep(0.05)


def assert_one_active_publisher(state: dict, who: str) -> None:
    """Invariant 1: one active publisher per language channel, and only the active one may be live."""
    active = state.get("active_interpreter_id")
    live = [p["participant_id"] for p in state["participants"] if p["ingest_connected"] or p["mic_active"]]
    assert len(live) <= 1, f"{who}: more than one participant is live: {live}"
    assert not live or live == [active], f"{who}: live participant {live} is not the active one ({active})"


async def main() -> None:
    configure("sqlite+aiosqlite://")
    await init_db()
    async with get_session() as s:
        event = await create_event(s, slug="handoff-demo", display_name="Handoff rehearsal")
        room = await create_room(s, event_id=event.id, display_name="Main stage")
        db_booth = await create_booth(
            s, event_id=event.id, room_id=room.id, language_code="en", language_name="English"
        )
        event_slug, room_id, booth_pk = event.slug, room.id, db_booth.id
    booth_id = make_booth_id(event_slug, room_id, "en")
    media_path = booth_id_to_mediamtx_path(booth_id)
    booth_url_path = f"/interpreter/{event_slug}/{room_id}/en"

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning", access_log=False))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    artifacts = Path(os.environ["HANDOFF_ARTIFACT_DIR"]) if os.environ.get("HANDOFF_ARTIFACT_DIR") else None
    if artifacts:
        artifacts.mkdir(parents=True, exist_ok=True)
    # The stub answers on plain HTTP, so pin the base: an HTTPS MEDIAMTX_WHIP_BASE in the environment
    # would otherwise send the tabs to a real service.
    previous_whip_base = settings.mediamtx_whip_base
    settings.mediamtx_whip_base = "http://localhost:8889"
    whip_host = urlparse(settings.mediamtx_whip_base).netloc
    # Production sets a strong BOOTH_ACCESS_TOKEN and the booth link carries it as ?token=.
    # Tabs authenticate their state fetch with it and take their role from the cookie.
    previous_access_token = settings.booth_access_token
    access_token = "handoff-smoke-booth-access-token-0123456789abcdef"
    settings.booth_access_token = access_token
    # The portal configures each booth path through MediaMTX's Control API; record what it asks for.
    control_api = FakeMediaMTXApi()
    previous_api_base = settings.mediamtx_api_base
    previous_http_client = portal_utils.get_http_client
    settings.mediamtx_api_base = "http://mediamtx-control.invalid:9997"
    portal_utils.get_http_client = lambda: control_api
    portal_utils._created_paths.clear()
    try:

        async def server_started() -> bool:
            if task.done():
                await task  # raises the start-up error, if there was one
                raise RuntimeError("the test server stopped before it started")
            return server.started

        await wait_for("the test server starts", server_started, timeout=30)
        async with async_playwright() as p, contextlib.AsyncExitStack() as cleanup:
            browser = await p.chromium.launch(
                args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
            )
            cleanup.push_async_callback(browser.close)
            options = {"viewport": {"width": 1440, "height": 900}, "permissions": ["microphone"]}
            if artifacts:
                options["record_video_dir"] = str(artifacts)

            # A separate page answers the tabs' real WHIP offers, standing in for MediaMTX.
            answerer_context = await browser.new_context()
            answerer = await answerer_context.new_page()
            await answerer.goto("about:blank")

            opened: list[Tab] = []
            contexts = []

            async def save_and_close() -> None:
                # Runs whether the checks passed or not, so a failed run still leaves screenshots, and
                # closing the contexts is what finishes writing the recordings. Each step only logs its own
                # error, so a crashed browser never hides the real failure. The answerer closes last,
                # because a tab's request still in flight may need it.
                if artifacts:
                    for t in opened:
                        try:
                            await t.page.screenshot(path=str(artifacts / f"handoff-{t.name}.png"), full_page=True)
                        except PlaywrightError as error:
                            print(f"could not screenshot {t.name}: {error}")
                for context in [*contexts, answerer_context]:
                    try:
                        await context.close()
                    except PlaywrightError as error:
                        print(f"could not close a browser context: {error}")
                for t in opened:
                    try:
                        if t.page.video:  # only set when recording, i.e. with an artifact folder
                            recording = Path(await t.page.video.path())
                            if recording.exists():
                                recording.rename(artifacts / f"handoff-{t.name}.webm")
                    except (PlaywrightError, OSError) as error:
                        print(f"could not save the recording of {t.name}: {error}")

            cleanup.push_async_callback(save_and_close)
            # Every WHIP session the stub has opened, by resource id, with how it ended: "deleted" when its
            # tab sent DELETE, "kicked" when a newer publisher took the path, as MediaMTX does.
            sessions: dict[str, dict] = {}

            async def open_tab(name: str, role: str) -> Tab:
                context = await browser.new_context(**options)
                contexts.append(context)
                await context.add_cookies(
                    [
                        {
                            "name": "session_token",
                            "value": create_participant_token(
                                booth_id=booth_pk,
                                role=role,
                                event_slug=event_slug,
                                room_id=room_id,
                                language_code="en",
                            ),
                            "url": origin,
                        }
                    ]
                )
                await context.add_init_script(INIT_SCRIPT)
                page = await context.new_page()
                tab = Tab(name, page)
                opened.append(tab)

                async def handle_other(route):
                    if urlparse(route.request.url).netloc == urlparse(origin).netloc:
                        await route.fallback()
                    else:
                        # Jitsi and fonts are not part of this flow, and nothing may reach a real MediaMTX.
                        await route.abort()

                async def handle_status(route):
                    await route.fulfill(json={"reachable": True})

                async def handle_transcription(route):
                    await route.fulfill(json={})

                async def handle_whip(route):
                    request = route.request
                    cors = {
                        "Access-Control-Allow-Origin": "*",
                        "Access-Control-Allow-Headers": "authorization, content-type",
                        "Access-Control-Allow-Methods": "POST, DELETE, OPTIONS",
                        "Access-Control-Expose-Headers": "Location",
                    }
                    # The booth's monitoring feed (sent as .../whep?monitor=1); there is no media here.
                    if urlparse(request.url).path.endswith("/whep"):
                        await route.fulfill(status=404, headers=cors)
                        return
                    if request.method == "OPTIONS":  # CORS preflight
                        await route.fulfill(status=204, headers=cors)
                        return
                    requested_path, resource_id = whip_target(request.url)
                    if request.method == "DELETE":  # the tab ends its publish: close MediaMTX's side too
                        session = sessions.get(resource_id)
                        # Only the tab's own session, at the booth path it was opened on, counts as released.
                        if session is None or session["tab"] != tab.name or session["path"] != requested_path:
                            await route.fulfill(status=404, headers=cors)
                            return
                        session["delete_sent"] = True
                        if session["ended"] is None:
                            session["ended"] = "deleted"
                            await answerer.evaluate(CLOSE_ANSWERER_SCRIPT, session["index"])
                            await route.fulfill(status=200, headers=cors)
                        else:  # already kicked by the next publisher: MediaMTX no longer knows it
                            await route.fulfill(status=404, headers=cors)
                        return
                    secret = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
                    # Redeemed for the path the tab actually posted to, not for the one we expect.
                    ticket = redeem_ticket(secret, requested_path)
                    entry = {
                        "tab": tab.name,
                        "path": requested_path,
                        "redeemed": ticket is not None,
                        "participant_id": ticket.participant_id if ticket else None,
                        "entitled": bool(ticket and still_entitled(ticket)),
                        "secret": secret,
                        "url": request.url,
                        "content_type": request.headers.get("content-type"),
                        "status": None,  # set once the stub has answered
                    }
                    tab.whip.append(entry)
                    if not entry["entitled"]:
                        entry["status"] = 401
                        await route.fulfill(status=401, headers=cors, body="ticket refused")
                        return

                    # The old tab's DELETE is fire-and-forget, so the new tab's publish can get here first.
                    # With overridePublisher (what the portal sets for booth paths) the new publisher wins and
                    # the old one on the same path is kicked; without it MediaMTX answers 409.
                    def live_on_path() -> list[dict]:
                        return [s for s in sessions.values() if s["path"] == requested_path and s["ended"] is None]

                    if live_on_path() and not override_publisher(requested_path, control_api):
                        entry["status"] = 409
                        await route.fulfill(status=409, headers=cors, body="path is busy")
                        return
                    # Answer first: a failed answer must not have kicked anyone.
                    answer = await answerer.evaluate(ANSWERER_SCRIPT, request.post_data)
                    # Kick and register with no await in between, so a concurrent publish on the same path
                    # always finds and kicks this one: at most one session per path is ever open.
                    kicked = live_on_path()
                    for session in kicked:
                        session["ended"] = "kicked"
                    resource_id = str(uuid.uuid4())
                    sessions[resource_id] = {
                        "tab": tab.name,
                        "path": requested_path,
                        "index": answer["index"],
                        "ended": None,
                        "delete_sent": False,
                    }
                    for session in kicked:
                        await answerer.evaluate(CLOSE_ANSWERER_SCRIPT, session["index"])
                    await route.fulfill(
                        status=201,
                        headers={
                            **cors,
                            "Content-Type": "application/sdp",
                            "Location": f"/{requested_path}/whip/{resource_id}",
                        },
                        body=answer["sdp"],
                    )
                    entry["status"] = 201  # only once the answer was sent

                await context.route("**/*", handle_other)
                await context.route("**/api/interpreter/status/**", handle_status)
                await context.route("**/transcription/**", handle_transcription)
                await context.route(lambda url: urlparse(url).netloc == whip_host, handle_whip)
                await page.goto(f"{origin}{booth_url_path}?token={access_token}")

                async def joined():
                    found = await tab.frames("in", "booth:joined")
                    return found[-1] if found else None

                try:
                    joined_frame = await wait_for(f"{name} joined the booth", joined)
                except AssertionError:
                    banner = (
                        await page.locator("#error-banner").inner_text()
                        if await page.locator("#error-banner").count()
                        else ""
                    )
                    raise AssertionError(
                        f"{name} never joined: url={page.url} banner={banner!r} errors={tab.errors} failed={tab.failed_requests} "
                        f"frames={await tab.raw()}"
                    ) from None
                tab.participant_id = joined_frame["participant_id"]
                return tab

            # Join order decides the active slot: the first interpreter in is active.
            a = await open_tab("A", "interpreter")
            b = await open_tab("B", "interpreter")
            c = await open_tab("C", "interpreter")
            k = await open_tab("K", "room_coordinator")
            everyone = [a, b, c, k]

            async def everyone_sees(count: int):
                states = [await t.state() for t in everyone]
                return all(s and len(s["participants"]) == count for s in states)

            await wait_for("all four tabs see four participants", lambda: everyone_sees(4))
            for t in everyone:
                state = await t.state()
                assert state["active_interpreter_id"] == a.participant_id, f"{t.name}: A should start active"

            # Mission Control turns the booth on; the active tab then publishes by itself.
            await k.send({"type": "booth:set-broadcast-unlocked", "unlocked": True})

            async def a_is_live():
                state = await a.state()
                me = next((p for p in state["participants"] if p["participant_id"] == a.participant_id), None)
                return bool(me and me["ingest_connected"] and me["mic_active"])

            await wait_for("A publishes after the booth is unlocked", a_is_live)
            assert await a.live_publishers() == 1
            assert [entry["status"] for entry in a.whip] == [201], a.whip
            first_ticket = a.whip[0]
            assert first_ticket["redeemed"] and first_ticket["entitled"], first_ticket
            assert first_ticket["participant_id"] == a.participant_id
            assert first_ticket["path"] == media_path, f"A posted to the wrong WHIP path: {first_ticket['url']}"
            # The handoff relies on MediaMTX letting the new active tab take over the path from the old one.
            assert override_publisher(media_path, control_api), (
                f"the booth path does not let a new publisher take over: {control_api.paths}"
            )
            assert control_api.paths.get(media_path, {}).get("overridePublisher") is True, control_api.paths
            assert redeem_ticket(first_ticket["secret"], media_path) is None, "a publish ticket must be single-use"

            # The role comes from the server-side session, not from what the client claims.
            # A join that asks for a higher role than the session grants is refused.
            forged_mark = await c.mark()
            for claimed in ("room_coordinator", "admin"):
                await c.send(
                    {
                        "type": "booth:join",
                        "role": claimed,
                        "participant_id": c.participant_id,
                        "display_name": "Forged",
                        "event_slug": event_slug,
                        "room_id": room_id,
                    }
                )

            async def forged_joins_refused():
                errors = await c.frames("in", "booth:error", forged_mark)
                return len(errors) >= 2 and all("does not permit joining as" in e["message"] for e in errors[:2])

            await wait_for("forged-role joins are refused", forged_joins_refused)
            state_c = await c.state()
            me_c = next(p for p in state_c["participants"] if p["participant_id"] == c.participant_id)
            assert me_c["role"] == "interpreter", f"a forged join changed C's role: {me_c}"

            # Interpreters who are not coordinators cannot take or hand out the slot, whatever role they claim.
            before = {t.name: await t.mark() for t in everyone}
            await c.send({"type": "booth:set-active", "target_id": c.participant_id})
            await c.send({"type": "booth:set-active", "target_id": c.participant_id, "role": "room_coordinator"})
            await b.send({"type": "booth:set-active", "target_id": b.participant_id, "role": "admin"})
            await c.send({"type": "booth:request-publish-ticket"})

            async def refusals():
                errors_c = await c.frames("in", "booth:error", before["C"])
                errors_b = await b.frames("in", "booth:error", before["B"])
                tickets_c = await c.frames("in", "booth:publish-ticket", before["C"])
                return len(errors_c) >= 2 and len(errors_b) >= 1 and tickets_c

            await wait_for("passive interpreters are refused", refusals)
            ticket_reply = (await c.frames("in", "booth:publish-ticket", before["C"]))[-1]
            assert "ticket" not in ticket_reply and ticket_reply.get("error"), "a passive tab must not get a ticket"
            assert booths.get_booth_sync(booth_id).active_interpreter_id == a.participant_id
            assert (await a.live_publishers()) == 1

            # The switch itself.
            marks = {t.name: await t.mark() for t in everyone}
            await k.send({"type": "booth:set-active", "target_id": b.participant_id})

            async def everyone_sees_active(tab: Tab) -> bool:
                for t in everyone:
                    if ((await t.state()) or {}).get("active_interpreter_id") != tab.participant_id:
                        return False
                return True

            async def released(tab: Tab) -> bool:
                """The tab reported its mic and ingest off since the switch began."""
                updates = await tab.frames("out", "booth:update-state", marks[tab.name])
                return any(u.get("mic_active") is False and u.get("ingest_connected") is False for u in updates)

            await wait_for("every tab sees B as active", lambda: everyone_sees_active(b))
            await wait_for("A reports mic and ingest off", lambda: released(a))
            await wait_for("A closes its publish connection", lambda: _is_zero(a.live_publishers()))

            async def b_publishes():
                got = await b.frames("in", "booth:publish-ticket", marks["B"])
                return bool(got) and bool(got[-1].get("ticket"))

            await wait_for("B receives a publish ticket", b_publishes)
            assert await b.frames("out", "booth:request-publish-ticket", marks["B"])

            async def b_whip_accepted():
                # The tab adds its audio track before it asks for a ticket and posts the offer, so a
                # live publisher alone does not mean the stub has accepted a request yet.
                return bool(b.accepted_whip()) and await _is_one(b.live_publishers())

            await wait_for("the stub accepts B's WHIP publish", b_whip_accepted)
            assert [entry["status"] for entry in b.whip] == [201], f"B needed more than one publish: {b.whip}"
            b_ticket = b.accepted_whip()[0]
            assert b_ticket["redeemed"] and b_ticket["entitled"], b_ticket
            assert b_ticket["participant_id"] == b.participant_id, "the ticket must belong to the new active tab"
            assert b_ticket["path"] == media_path, f"B posted to the wrong WHIP path: {b_ticket['url']}"
            assert redeem_ticket(b_ticket["secret"], media_path) is None
            assert len(a.whip) == 1, f"A must not publish again after the switch: {a.whip}"

            # A ticket is bound to the booth's path: a fresh one is refused, and spent, for any other path.
            fresh_mark = await b.mark()
            await b.send({"type": "booth:request-publish-ticket"})

            async def fresh_ticket():
                got = await b.frames("in", "booth:publish-ticket", fresh_mark)
                return got[-1].get("ticket") if got else None

            fresh = await wait_for("B gets a fresh ticket", fresh_ticket)
            # Looked at without redeeming it, so the refusals below come from the path, not from a ticket that
            # was never stored.
            stored = _tickets.get(_ticket_key(fresh))
            assert stored is not None and stored.path == media_path, (
                f"the fresh ticket is not live for the booth: {stored}"
            )
            assert stored.participant_id == b.participant_id, "the fresh ticket must belong to B"
            assert redeem_ticket(fresh, "another-event/1/en") is None, "a ticket must not work for another path"
            assert redeem_ticket(fresh, media_path) is None, "a ticket shown for the wrong path is spent"

            async def live_everywhere(tab: Tab) -> bool:
                for t in everyone:
                    state = await t.state()
                    me = next((p for p in state["participants"] if p["participant_id"] == tab.participant_id), None)
                    if not (me and me["ingest_connected"] and me["mic_active"]):
                        return False
                return True

            async def check_settled(new: Tab, old: Tab, sessions_so_far: list[str]) -> None:
                """After a switch from ``old`` to ``new``: one active tab, one publisher, the old one let go."""
                # Exactly one tab shows itself as active, and every tab holds the same booth state.
                tiles = {
                    t.name: await t.page.locator(".participant-tile.active strong").all_inner_texts() for t in everyone
                }
                assert any("(You)" in x for x in tiles[new.name]), f"{new.name} does not show itself active: {tiles}"
                for t in everyone:
                    if t is not new:
                        assert not any("(You)" in x for x in tiles[t.name]), (
                            f"{t.name} still shows itself active: {tiles}"
                        )
                    assert len(tiles[t.name]) == 1, f"{t.name} shows {len(tiles[t.name])} active tiles"
                    # Not only now: no render on this tab, during a switch or before it, marked two tiles active.
                    most = await t.max_active_tiles()
                    assert most == 1, f"{t.name} once showed {most} active tiles"
                assert sum([await t.live_publishers() for t in everyone]) == 1
                # MediaMTX's side: the old session ended and the new one is the only one open.
                ordered = list(sessions.values())
                assert [s["tab"] for s in ordered] == sessions_so_far, f"WHIP sessions: {sessions}"
                assert [s["ended"] is None for s in ordered] == [False] * (len(ordered) - 1) + [True], sessions
                # The override would end the old session anyway, so check that the old tab let go of it. Its
                # DELETE is fire-and-forget and may arrive after the new publish, which is why it is waited for.
                old_session = next(s for s in reversed(ordered[:-1]) if s["tab"] == old.name)
                await wait_for(
                    f"{old.name} sends DELETE for its WHIP session", lambda: _is_true(old_session["delete_sent"])
                )
                # The old tab let go of the microphone (its tracks are muted or ended); the new one is capturing.
                old_mic = await old.mic_capture_state()
                assert old_mic["total"] > 0 and old_mic["delivering"] == 0, (
                    f"{old.name} still captures audio: {old_mic}"
                )
                assert (await new.mic_capture_state())["delivering"] > 0, f"{new.name} should be capturing audio"
                # The whole booth state, not a chosen part: every tab gets the same broadcast.
                states = {t.name: await t.state() for t in everyone}
                first = states[a.name]
                for name, state in states.items():
                    differs = sorted(k for k in set(first) | set(state) if first.get(k) != state.get(k))
                    assert not differs, f"{name} disagrees with A on {differs}: {state}"
                assert booths.get_booth_sync(booth_id).active_interpreter_id == new.participant_id

            await wait_for("every tab sees B live", lambda: live_everywhere(b))
            await check_settled(b, a, ["A", "B"])

            # The same switch the way interpreters make it in the booth: B, now active, presses PASS MIC; the
            # offer reaches the passive interpreters A and C, and A presses TAKE OVER, which flashes while it stands.
            marks = {t.name: await t.mark() for t in everyone}
            await b.page.locator("#handover-btn").click()

            async def offer_shown(tab: Tab) -> bool:
                button = tab.page.locator("#handover-btn")
                return "state-flash-yellow" in (await button.get_attribute("class") or "") and await button.is_enabled()

            for passive in (a, c):
                await wait_for(
                    f"{passive.name} sees the offer (TAKE OVER flashes)", lambda tab=passive: offer_shown(tab)
                )
                assert await passive.page.locator("#handover-label").inner_text() == "TAKE OVER"
            await a.page.locator("#handover-btn").click()

            await wait_for("every tab sees A as active after TAKE OVER", lambda: everyone_sees_active(a))
            # It was the booth's handover that moved the mic, and the server refused nothing on the way.
            assert await b.frames("out", "booth:initiate-handoff", marks["B"]), "PASS MIC did not offer the mic"
            assert await a.frames("out", "booth:accept-handoff", marks["A"]), "TAKE OVER did not accept the offer"
            for t in everyone:
                refused = await t.frames("in", "booth:error", marks[t.name])
                assert not refused, f"{t.name} got an error during the handover: {refused}"

            await wait_for("B reports mic and ingest off", lambda: released(b))
            await wait_for("B closes its publish connection", lambda: _is_zero(b.live_publishers()))

            async def a_whip_accepted_again():
                return len(a.accepted_whip()) == 2 and await _is_one(a.live_publishers())

            await wait_for("the stub accepts A's new WHIP publish", a_whip_accepted_again)
            assert [entry["status"] for entry in a.whip] == [201, 201], f"A needed more than one publish: {a.whip}"
            a_ticket = a.accepted_whip()[-1]
            assert a_ticket["participant_id"] == a.participant_id, "the ticket must belong to the new active tab"
            assert a_ticket["path"] == media_path, f"A posted to the wrong WHIP path: {a_ticket['url']}"
            assert redeem_ticket(a_ticket["secret"], media_path) is None
            assert len(b.whip) == 1, f"B must not publish again after passing the mic: {b.whip}"
            assert not c.whip, f"the passive tab C saw the offer but must not publish: {c.whip}"
            await wait_for("every tab sees A live", lambda: live_everywhere(a))
            await check_settled(a, b, ["A", "B", "A"])

            # No state any tab ever received had two live publishers, and no mic reached the speakers.
            # The speaker check only means something if the tabs that held the mic built a mic audio graph.
            for publisher in (a, b):
                assert await publisher.mic_source_count() > 0, f"{publisher.name}: no mic audio graph was observed"
            for t in everyone:
                for frame in await t.raw():
                    if frame["dir"] != "in":
                        continue
                    data = json.loads(frame["data"])
                    if data.get("type") in {"booth:state", "booth:joined"} and data.get("state"):
                        assert_one_active_publisher(data["state"], t.name)
                assert not await t.mic_reaches_speakers(), (
                    f"{t.name}: microphone audio reached AudioContext.destination"
                )
                assert not t.errors, f"{t.name}: {t.errors}"
        print(
            "PASS: set-active handoff and PASS MIC / TAKE OVER back, one live publisher, old tab released the mic, "
            "single-use ticket for the new active tab, passive tabs refused, tabs converged, mic never routed to speakers"
        )
    finally:
        settings.mediamtx_whip_base = previous_whip_base
        settings.booth_access_token = previous_access_token
        settings.mediamtx_api_base = previous_api_base
        portal_utils.get_http_client = previous_http_client
        server.should_exit = True
        try:
            # A server stuck before it started does not see should_exit; wait_for cancels it rather than hang the job.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(task, timeout=10)
        finally:
            # Also when the server task failed: its error still surfaces, after the socket and database are released.
            sock.close()
            await dispose()


async def _is_zero(awaitable) -> bool:
    return await awaitable == 0


async def _is_true(value: bool) -> bool:
    return value


async def _is_one(awaitable) -> bool:
    return await awaitable == 1


if __name__ == "__main__":
    asyncio.run(main())
