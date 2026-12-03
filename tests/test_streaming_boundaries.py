from __future__ import annotations

import asyncio
import queue

import httpx
import pytest

from portal.transcription.providers.nvidia import finish_audio
from portal.translations.engine import TranslationEngineError
from portal.translations.stream_http import MAX_EVENT_CHARS, sse_events
from portal.tts.text_stream import phrase_end, spoken_phrases


@pytest.mark.anyio
@pytest.mark.parametrize("line", ["data:\n", ":\n", "ignored: value\n"])
async def test_sse_limit_counts_field_overhead_and_comments(line):
    body = line * (MAX_EVENT_CHARS // len(line) + 1) + "\n"
    with pytest.raises(TranslationEngineError, match="limit"):
        _ = [event async for event in sse_events(httpx.Response(200, text=body))]


class OversizedLine(httpx.AsyncByteStream):
    def __init__(self):
        self.finished = False

    async def __aiter__(self):
        for _ in range(20):
            yield b"x" * 4096
        self.finished = True
        yield b"\n\n"


@pytest.mark.anyio
async def test_sse_rejects_a_long_line_before_buffering_the_whole_response():
    body = OversizedLine()
    response = httpx.Response(200, stream=body)
    with pytest.raises(TranslationEngineError, match="limit"):
        _ = [event async for event in sse_events(response)]
    assert not body.finished


@pytest.mark.anyio
@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
async def test_sse_accepts_fragmented_multiline_events_and_resets_each_budget(newline):
    body = f': comment{newline}data: {{"text":{newline}data: "hi"}}{newline}{newline}' * 2

    class Fragmented(httpx.AsyncByteStream):
        async def __aiter__(self):
            for char in body:
                yield char.encode()

    response = httpx.Response(200, stream=Fragmented())
    assert [event async for event in sse_events(response)] == [{"text": "hi"}] * 2


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["a" * 120 + " ", "a" * 120 + ". ", "short " + "a" * 120 + " "])
async def test_spoken_phrases_enforce_the_character_limit(text):
    async def chunks():
        yield text

    phrases = [phrase async for phrase in spoken_phrases(chunks())]
    assert "".join(phrases) == text
    assert all(len(phrase) <= 96 for phrase in phrases)
    assert phrase_end(text) <= 96


@pytest.mark.anyio
async def test_riva_eof_does_not_block_the_loop_and_drains_queued_audio():
    audio = queue.Queue(maxsize=1)
    audio.put_nowait(b"queued audio")
    loop = asyncio.get_running_loop()
    caption_ran = asyncio.Event()
    consumed = []

    async def caption():
        await asyncio.sleep(0)
        caption_ran.set()

    def riva():
        asyncio.run_coroutine_threadsafe(caption(), loop).result(timeout=1)
        while (chunk := audio.get(timeout=1)) is not None:
            consumed.append(chunk)

    worker = loop.run_in_executor(None, riva)
    await asyncio.wait_for(finish_audio(audio, worker), 1)
    assert caption_ran.is_set()
    assert consumed == [b"queued audio"]


@pytest.mark.anyio
async def test_riva_eof_stops_waiting_if_the_worker_exits_with_a_full_queue():
    audio = queue.Queue(maxsize=1)
    audio.put_nowait(b"queued audio")

    async def exits():
        await asyncio.sleep(0)

    worker = asyncio.create_task(exits())
    await asyncio.wait_for(finish_audio(audio, worker), 1)
    assert audio.get_nowait() == b"queued audio"
