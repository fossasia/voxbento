"""Exercise committed captions → streamed HTTP translation → TTS → real browser playback.

Run: PYTHONPATH=. uv run --with playwright==1.58.0 python tests/listener_streaming_browser.py
AI endpoints and PCM are deterministic stubs. HTTP, database, authorized WebSockets,
the listener module and the Web Audio clock are real. WHEP is deliberately unavailable.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from browser_harness import CHROMIUM_ARGS, live_portal, offline_cdn
from listener_channel_switch_browser import JOIN_CODE, PROBE_SCRIPT, choose, seed
from playwright.async_api import async_playwright, expect

import portal.globals as pg
from portal.config import settings
from portal.crypto import encrypt_val
from portal.database import get_session
from portal.models import Event, Room
from portal.transcription.aggregator import CaptionAggregator
from portal.translations.worker import reset_worker_state
from portal.tts import worker as tts_worker
from portal.tts.providers import deepgram
from portal.websockets.manager import broadcast_transcription, tts_manager


class SpeechSocket:
    """Answer the real Deepgram adapter's Speak/Flush messages with silent PCM."""

    def __init__(self, underrun=False):
        self.underrun = underrun
        self.producer = None
        self.producers = []
        self.responses = asyncio.Queue()
        self.messages = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        for producer in self.producers:
            producer.cancel()
        await asyncio.gather(*self.producers, return_exceptions=True)

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.responses.get()

    async def send(self, data):
        event = json.loads(data)
        self.messages.append(event)
        if event["type"] == "Flush":
            previous = self.producer

            async def produce():
                if previous is not None:
                    await previous
                for index, delay in enumerate((0.01, 0.01, 0.06, 0.13, 0.02, 0.09, 0.04, 0.11, 0.03, 0.02)):
                    await asyncio.sleep(0.8 if self.underrun and index == 4 else delay)
                    await self.responses.put(b"\0\0" * 2400)
                await self.responses.put('{"type":"Flushed"}')

            self.producer = asyncio.create_task(produce())
            self.producers.append(self.producer)


async def rehearse(browser, run: int) -> None:
    finish_translation = asyncio.Event()
    http_completed = asyncio.Event()

    class TranslationBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"Bonjour a tous, "}}]}\n\n'
            await finish_translation.wait()
            yield b'data: {"choices":[{"delta":{"content":"nous testons la traduction."}}]}\n\n'
            yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            http_completed.set()

    def translate(request):
        assert request.url.host == "api.groq.com", "no real HTTP AI calls are allowed in this rehearsal"
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, stream=TranslationBody(), headers={"content-type": "text/event-stream"})

    socket = SpeechSocket(underrun=run == 4)
    async with httpx.AsyncClient(transport=httpx.MockTransport(translate)) as client:
        with (
            patch.object(settings, "streaming_interpretation_enabled", True),
            patch.object(pg, "shared_http_client", client),
            patch.object(deepgram, "websockets", SimpleNamespace(connect=lambda *args, **kwargs: socket)),
        ):
            async with live_portal() as origin:
                ch, event_id = await seed(run)
                async with get_session() as session:
                    room = await session.get(Room, ch.room_id)
                    room.floor_language_code = "en"
                    room.floor_translation_provider = "groq"
                    room.floor_translation_model = "test"
                    room.floor_tts_provider = "deepgram"
                    if run == 2:
                        room.floor_source = "program_ingest"
                        room.program_sync_offset_ms = 750
                    event = await session.get(Event, event_id)
                    event.encrypted_groq_api_key = encrypt_val("stub-only")
                    event.encrypted_deepgram_api_key = encrypt_val("stub-only")
                tts_worker.invalidate_config(ch.room_id)
                reset_worker_state()
                context = await browser.new_context()
                await context.add_init_script(
                    PROBE_SCRIPT
                    + """
                    const recordedStart = AudioBufferSourceNode.prototype.start;
                    AudioBufferSourceNode.prototype.start = function (...args) {
                        const result = recordedStart.apply(this, args);
                        this.__speech.startTime = args[0] || this.context.currentTime;
                        this.__speech.endTime = this.__speech.startTime + this.buffer.duration;
                        return result;
                    };
                """
                )
                page = await context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                await page.route(f"{origin}/media/**", lambda route: route.fulfill(status=503))
                await page.route("https://cdn.tailwindcss.com/**", offline_cdn)
                started = time.monotonic()
                aggregator = CaptionAggregator(broadcast_transcription, room_id=ch.room_id)
                try:
                    await page.goto(f"{origin}/listener/{ch.slug}?code={JOIN_CODE}")
                    await choose(page, "Source Audio", "Floor Audio (Original)")
                    await choose(page, "Target Language", "French")
                    await page.locator('label[for="tts-sync-toggle"]').click()
                    await expect(page.locator("#tts-sync-toggle")).to_be_checked()
                    await page.wait_for_function(
                        "window.__probe.sockets.some(ws => ws.url.includes('/ws/tts/') && ws.readyState === 1)"
                    )
                    legacy_path = f"/ws/tts/{ch.room_id}/fr/{ch.booth('floor')}"
                    await page.evaluate(
                        """path => new Promise(resolve => {
                        window.__legacyFrames = [];
                        const socket = window.__legacySocket = new window.__NativeWebSocket('ws://' + location.host + path);
                        socket.binaryType = 'arraybuffer';
                        socket.onmessage = event => {
                            const frame = window.TTSParser.parseFrame(event.data);
                            window.__legacyFrames.push({header: frame.header, bytes: frame.audioBytes.byteLength});
                        };
                        socket.onopen = resolve;
                    })""",
                        legacy_path,
                    )
                    assert any(tts_manager._streaming_clients), "new client must negotiate streaming"
                    await aggregator.handle_partial(ch.booth("floor"), "Today we are testing continuous interpreted")
                    await aggregator.handle_partial(
                        ch.booth("floor"), "Today we are testing continuous interpreted speech"
                    )
                    await page.wait_for_function("window.__probe.speech.some(item => item.ended)", timeout=5000)
                    assert aggregator._hypotheses, "PCM must render before the STT final result"
                    assert not http_completed.is_set(), "PCM must render before translation's completion event"
                    assert await page.evaluate("window.__legacyFrames.every(frame => frame.bytes === 0)")
                    rendered_before_complete = time.monotonic() - started
                    finish_translation.set()
                    await page.wait_for_function("window.__legacyFrames.some(frame => frame.bytes > 0)", timeout=5000)
                    await page.wait_for_function("window.__probe.speech.length === 20", timeout=5000)
                    speech = await page.evaluate("window.__probe.speech")
                    gaps = [right["startTime"] - left["endTime"] for left, right in zip(speech, speech[1:])]
                    assert all(gap >= -1e-6 for gap in gaps), "speech buffers must never overlap"
                    if run == 4:
                        assert any(gap >= 0.25 for gap in gaps), "an actual underrun must reanchor safely"
                    else:
                        assert all(abs(gap) < 1e-6 for gap in gaps), speech
                    legacy = await page.evaluate("window.__legacyFrames.filter(frame => frame.bytes > 0)")
                    assert len(legacy) == 1 and legacy[0]["bytes"] == 96000
                    assert "audio_chunk_index" not in legacy[0]["header"]
                    await expect(page.locator("#caption-history")).to_contain_text("nous testons la traduction.")
                    assert not errors, errors
                    print(
                        f"PASS run {run}: 20 ordered PCM chunks under controlled jitter (underrun={run == 4}); audio rendered before STT final and LLM completion; legacy atomic bundle preserved ({rendered_before_complete:.3f}s rehearsal time, not provider latency; program offset={'750ms' if run == 2 else 'none'})"
                    )
                finally:
                    finish_translation.set()
                    try:
                        await aggregator.close()
                    finally:
                        try:
                            await context.close()
                        finally:
                            tts_worker.invalidate_config(ch.room_id)
                            reset_worker_state()


async def latency_trial(browser, enabled: bool) -> float:
    """Same STT/HTTP/TTS timing fixture, real first-rendered browser audio."""
    from portal import tasks

    class TranslationBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(0.05)
            yield b'data: {"choices":[{"delta":{"content":"Bonjour a tous, "}}]}\n\n'
            await asyncio.sleep(0.55)
            yield b'data: {"choices":[{"delta":{"content":"nous testons la traduction."},"finish_reason":"stop"}]}\n\n'

    async def translate(request):
        assert request.url.host == "api.groq.com"
        if json.loads(request.content).get("stream"):
            return httpx.Response(200, stream=TranslationBody(), headers={"content-type": "text/event-stream"})
        await asyncio.sleep(0.6)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Bonjour a tous, nous testons la traduction."}}]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(translate)) as client:
        with (
            patch.object(settings, "streaming_interpretation_enabled", enabled),
            patch.object(pg, "shared_http_client", client),
            patch.object(deepgram, "websockets", SimpleNamespace(connect=lambda *args, **kwargs: SpeechSocket())),
        ):
            async with live_portal() as origin:
                ch, event_id = await seed(20 + int(enabled))
                async with get_session() as session:
                    room = await session.get(Room, ch.room_id)
                    room.floor_language_code = "en"
                    room.floor_translation_provider = "groq"
                    room.floor_translation_model = "test"
                    room.floor_tts_provider = "deepgram"
                    event = await session.get(Event, event_id)
                    event.encrypted_groq_api_key = encrypt_val("stub-only")
                    event.encrypted_deepgram_api_key = encrypt_val("stub-only")
                tts_worker.invalidate_config(ch.room_id)
                reset_worker_state()
                context = await browser.new_context()
                await context.add_init_script(PROBE_SCRIPT)
                page = await context.new_page()
                await page.route(f"{origin}/media/**", lambda route: route.fulfill(status=503))
                await page.route("https://cdn.tailwindcss.com/**", offline_cdn)
                aggregator = CaptionAggregator(broadcast_transcription, room_id=ch.room_id)
                final_task = None
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                try:
                    await page.goto(f"{origin}/listener/{ch.slug}?code={JOIN_CODE}")
                    await choose(page, "Source Audio", "Floor Audio (Original)")
                    await choose(page, "Target Language", "French")
                    await page.locator('label[for="tts-sync-toggle"]').click()
                    await page.wait_for_function(
                        "window.__probe.sockets.some(ws => ws.url.includes('/ws/tts/') && ws.readyState === 1)"
                    )
                    started = time.monotonic()
                    await aggregator.handle_partial(ch.booth("floor"), "Today we are testing continuous interpreted")
                    await asyncio.sleep(0.1)
                    await aggregator.handle_partial(
                        ch.booth("floor"), "Today we are testing continuous interpreted speech"
                    )

                    async def finish_source():
                        await asyncio.sleep(0.7)
                        await aggregator.handle_final(
                            ch.booth("floor"), "Today we are testing continuous interpreted speech."
                        )

                    final_task = asyncio.create_task(finish_source())
                    await page.wait_for_function("window.__probe.speech.some(item => item.ended)", timeout=10000)
                    elapsed = time.monotonic() - started
                    if enabled:
                        assert not final_task.done(), "incremental PCM must render before STT finalization"
                    else:
                        assert final_task.done(), "atomic mode should retain its existing finalization gate"
                    await final_task
                    async with asyncio.timeout(8):
                        while tasks._tasks:
                            await asyncio.sleep(0.02)
                    assert not errors, errors
                    print(
                        f"PASS latency fixture: streaming={enabled}, first rendered PCM={elapsed:.3f}s (synthetic STT/provider timings)"
                    )
                    return elapsed
                finally:
                    if final_task is not None:
                        final_task.cancel()
                        await asyncio.gather(final_task, return_exceptions=True)
                    await aggregator.close()
                    await context.close()
                    tts_worker.invalidate_config(ch.room_id)
                    reset_worker_state()


async def review_recovery_trial(browser) -> None:
    """Exercise the review's toggle/capability and playback-error paths without WHEP."""
    from browser_harness import until
    from listener_channel_switch_browser import enable_voice_recovery, expect_voice_recovery, speech_playing
    from sqlalchemy import select

    from portal.models import RoomTranslationLanguage

    async with live_portal() as origin:
        ch, _ = await seed(40)
        async with get_session() as session:
            german = await session.scalar(
                select(RoomTranslationLanguage).where(
                    RoomTranslationLanguage.room_id == ch.room_id,
                    RoomTranslationLanguage.language_code == "de",
                )
            )
            german.tts_enabled = False
        context = await browser.new_context()
        await context.add_init_script(PROBE_SCRIPT)
        page = await context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.route(f"{origin}/media/**", lambda route: route.fulfill(status=503))
        await page.route("https://cdn.tailwindcss.com/**", offline_cdn)
        from listener_channel_switch_browser import Feeds

        feeds = Feeds(ch)

        async def send(target, caption, translation, *, error=None, frames=0):
            await tts_manager.broadcast_bundle(
                ch.room_id,
                target,
                ch.booth("floor"),
                bytes(2 * frames),
                segment_id=f"review-{feeds.next_seq('floor')}",
                seq=feeds.seqs["floor"],
                caption=caption,
                translation=translation,
                error=error,
                audio_pending=False,
            )

        try:
            await page.goto(f"{origin}/listener/{ch.slug}?code={JOIN_CODE}")
            await choose(page, "Source Audio", "Floor Audio (Original)")
            await choose(page, "Target Language", "French")
            await enable_voice_recovery(page, ch)
            await choose(page, "Source Audio", "Spanish")
            await expect(page.locator("#tts-sync-toggle")).not_to_be_checked()
            await choose(page, "Source Audio", "Floor Audio (Original)")
            await choose(page, "Target Language", "French")
            await expect(page.locator("#tts-sync-toggle")).not_to_be_checked()
            await enable_voice_recovery(page, ch)
            elapsed = await expect_voice_recovery(page, feeds)
            print(
                f"PASS review: returning from Spanish clears voice; explicit re-enable and French socket await recover speech in {elapsed:.3f}s (1.5s bound)"
            )

            await choose(page, "Target Language", "German")
            await expect(page.locator("#tts-sync-toggle")).to_be_checked()
            await page.wait_for_function(
                "path => window.__probe.sockets.some(socket => new URL(socket.url).pathname === path && socket.readyState === 1 && !new URL(socket.url).searchParams.has('streaming'))",
                arg=ch.tts_path("floor", "de"),
            )
            await until(lambda: ch.server_tts_sockets() == {ch.tts_key("floor", "de"): 1}, "caption-only German socket")
            await page.evaluate(
                """path => {
                window.__reviewTextBundles = 0;
                const socket = window.__probe.sockets.find(socket =>
                    new URL(socket.url).pathname === path && socket.readyState === 1);
                socket.addEventListener('message', () => { window.__reviewTextBundles++; });
            }""",
                ch.tts_path("floor", "de"),
            )
            await send("de", "Read the first caption", "Erster Satz", error="tts_error")
            await send("de", "Read the next caption", "Zweiter Satz")
            await page.wait_for_function("window.__reviewTextBundles >= 2")
            await expect(page.locator("#caption-history")).not_to_contain_text("Read the next caption")
            await expect(page.locator("#caption-history")).not_to_contain_text("Zweiter Satz")
            await expect(page.locator("#caption-history")).to_contain_text("Read the next caption", timeout=4500)
            await expect(page.locator("#caption-history")).to_contain_text("Zweiter Satz")
            print(
                "PASS review: saved voice toggle on a caption-only language retains the reading delay and requests no streaming audio"
            )

            await choose(page, "Target Language", "French")
            await enable_voice_recovery(page, ch)
            await page.evaluate("""() => {
                const start = AudioBufferSourceNode.prototype.start;
                window.__reviewStartFailed = false;
                AudioBufferSourceNode.prototype.start = function (...args) {
                    if (!window.__reviewStartFailed && this.buffer && this.buffer.length === 24000) {
                        window.__reviewStartFailed = true;
                        throw new Error('intentional review playback failure');
                    }
                    return start.apply(this, args);
                };
            }""")
            started = time.monotonic()
            await send("fr", "Browser playback failed", "Lecture impossible", frames=24000)
            await send("fr", "Ready after playback failure", "La suite", frames=48001)
            await until(lambda: speech_playing(page, 48001), "ready speech after source.start failure", timeout=1.5)
            assert await page.evaluate("window.__reviewStartFailed")
            await expect(page.locator("#caption-history")).to_contain_text("Browser playback failed")
            assert not errors, errors
            print(
                f"PASS review: a real source.start exception retains history and releases the next buffer in {time.monotonic() - started:.3f}s (1.5s bound)"
            )
        finally:
            await context.close()


async def main() -> None:
    async with async_playwright() as playwright:
        options = {"headless": True, "args": CHROMIUM_ARGS}
        if os.environ.get("BROWSER_EXECUTABLE_PATH"):
            options["executable_path"] = os.environ["BROWSER_EXECUTABLE_PATH"]
        browser = await playwright.chromium.launch(**options)
        try:
            for run in range(1, 5):
                await rehearse(browser, run)
            atomic = await latency_trial(browser, False)
            incremental = await latency_trial(browser, True)
            assert incremental < atomic - 0.5, (atomic, incremental)
            print(f"PASS controlled latency reduction: {atomic:.3f}s -> {incremental:.3f}s; not real-provider latency")
            await review_recovery_trial(browser)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
