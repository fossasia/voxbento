from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from portal.config import settings
from portal.transcription import aggregator as aggregator_module
from portal.transcription.aggregator import CaptionAggregator, CaptionAllocation, booth_caption_lock, floor_caption_lock
from portal.transcription.providers import nvidia
from portal.transcription.realtime_turns import RealtimeTurns
from portal.transcription.stable_prefix import MAX_HYPOTHESIS_CHARS, StablePrefixBuffer
from portal.translations.engine import EngineKind, Language, TranslationContext, TranslationEngineError
from portal.translations.prompts import MAX_PROMPT_CHARS, build_interpretation_messages
from portal.translations.providers.base import ProviderEngine
from portal.translations.providers.openai import ReasoningFilter
from portal.translations.rolling_context import SourceWindow, source_window


@pytest.fixture
def aggregate(monkeypatch):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    aggregator = CaptionAggregator(AsyncMock(), room_id=1)
    aggregator.partial_timing = AsyncMock(return_value={})
    aggregator._allocate_floor_sequence = AsyncMock(return_value=CaptionAllocation(1))
    aggregator.publish_final = AsyncMock()
    return aggregator


def test_stable_prefix_waits_for_agreement_and_keeps_lookahead():
    buffer = StablePrefixBuffer()
    buffer.observe("We are testing live translation today", 0)
    assert buffer.pop() is None
    buffer.observe("We are testing live translation today together", 0.1)
    commit = buffer.pop()
    assert commit.text == "We are testing live translation"
    assert commit.lookahead == "today together"
    assert buffer.finish("We are testing live translation today together.") == "today together."


def test_restored_hypothesis_does_not_repeat_an_already_spoken_prefix():
    buffer = StablePrefixBuffer(minimum=2, holdback=1)
    buffer.observe("Send it to Paris today", 0)
    buffer.observe("Send it to Paris today please", 0.1)
    assert buffer.pop().text == "Send it to Paris today"
    buffer.observe("Send it", 0.2)
    buffer.observe("Send it to Paris today please", 0.3)
    assert buffer.pop(force=True) is None
    assert buffer.finish("Send it to Paris today please.") == "please."


@pytest.mark.parametrize("text", ["€50 today", "$50 today", '"Hello today"'])
def test_uncommitted_source_preserves_leading_symbols(text):
    buffer = StablePrefixBuffer(minimum=1, holdback=0)
    buffer.observe(text, 0)
    assert buffer.remaining == text
    assert buffer.finish(text) == text
    buffer.observe(text, 0.1)
    assert buffer.pop().text == text


def test_overflow_does_not_finalize_a_retracted_hypothesis():
    buffer = StablePrefixBuffer()
    buffer.observe("Send it to Paris", 0)
    buffer.observe("x" * (MAX_HYPOTHESIS_CHARS + 1), 0.1)
    assert buffer.finish() == ""
    assert buffer.finish("Send it to London.") == "Send it to London."


@pytest.mark.parametrize("split", [1, 7, 100])
def test_reasoning_filter_uses_original_unicode_offsets(split):
    text = "<THINK>İ</ThInK>Bonjour"
    filter_ = ReasoningFilter()
    assert (
        "".join(filter_.push(text[i : i + split]) for i in range(0, len(text), split)) + filter_.finish() == "Bonjour"
    )


def test_reasoning_filter_preserves_a_literal_trailing_less_than_sign():
    filter_ = ReasoningFilter()
    assert filter_.push("x <") + filter_.finish() == "x <"


@pytest.mark.anyio
async def test_realtime_turns_ignore_non_string_event_types(aggregate):
    turns = RealtimeTurns(aggregate, "room-1-floor")
    for kind in ([], {}, None, 7):
        await turns.feed({"type": kind})
    assert not turns.turns


@pytest.mark.anyio
@pytest.mark.parametrize("commit_prefix", [False, True])
async def test_failed_realtime_item_discards_unconfirmed_tail_and_releases_successor(aggregate, commit_prefix):
    turns = RealtimeTurns(aggregate, "room-1-floor")
    try:
        await turns.feed({"type": "input_audio_buffer.committed", "item_id": "failed", "previous_item_id": None})
        await turns.feed(
            {
                "type": "conversation.item.input_audio_transcription.delta",
                "item_id": "failed",
                "delta": "We are testing live translation today",
            }
        )
        if commit_prefix:
            await turns.feed(
                {"type": "conversation.item.input_audio_transcription.delta", "item_id": "failed", "delta": " together"}
            )
        spoken = [call.args[1] for call in aggregate.publish_final.await_args_list]
        assert spoken == (["We are testing live translation"] if commit_prefix else [])
        await turns.feed({"type": "conversation.item.input_audio_transcription.failed", "item_id": "failed"})
        assert [call.args[1] for call in aggregate.publish_final.await_args_list] == spoken
        assert aggregate.broadcast_callback.await_args.args[1]["status"] == "clear"
        await turns.feed({"type": "input_audio_buffer.committed", "item_id": "next", "previous_item_id": "failed"})
        await turns.feed(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "next",
                "transcript": "Next confirmed sentence.",
            }
        )
        assert [call.args[1] for call in aggregate.publish_final.await_args_list] == spoken + [
            "Next confirmed sentence."
        ]
    finally:
        await aggregate.close()


@pytest.mark.parametrize(
    "final,tail",
    [
        ("We were testing live translation today", "translation today"),
        ("We are really testing live translation today", "translation today"),
        ("We testing live translation today", "translation today"),
        ("We are testing live translation today!", "translation today!"),
    ],
)
def test_edits_to_committed_prefix_do_not_replay_it(final, tail):
    buffer = StablePrefixBuffer(minimum=4)
    for text in ("We are testing live translation", "We are testing live translation today"):
        buffer.observe(text, 0)
    assert buffer.pop().text == "We are testing live"
    assert buffer.finish(final) == tail


def test_revised_uncommitted_words_remain_available():
    buffer = StablePrefixBuffer()
    buffer.observe("We are testing live apple sauce", 0)
    buffer.observe("We are testing live apple sauce now", 0)
    assert buffer.pop().text == "We are testing live apple"
    assert buffer.finish("We are testing live apple juice now") == "juice now"


def test_case_punctuation_and_unicode_normalization_do_not_repeat_prefix():
    buffer = StablePrefixBuffer(holdback=1, minimum=1)
    buffer.observe("Café opens today", 0)
    buffer.observe("CAFE\u0301 opens today soon", 0)
    assert buffer.pop().text == "CAFÉ opens today"
    assert buffer.finish("Café opens today, soon!") == "soon!"


def test_cjk_source_without_spaces_has_incremental_boundaries():
    buffer = StablePrefixBuffer(holdback=2, minimum=2)
    buffer.observe("今天我们学习中文", 0)
    buffer.observe("今天我们学习中文翻译", 0)
    assert buffer.pop().text == "今天我们学习中文"
    assert buffer.finish("今天我们学习中文翻译。") == "翻译。"


def test_oversized_hypothesis_stops_speculation_without_losing_final_tail():
    buffer = StablePrefixBuffer(minimum=1, holdback=1)
    buffer.observe("one two three", 0)
    buffer.observe("one two three four", 0)
    assert buffer.pop().text == "one two three"
    final = "one two three " + "z " * MAX_HYPOTHESIS_CHARS
    buffer.observe(final, 1)
    assert buffer.pop(force=True) is None
    assert len(buffer.text) < MAX_HYPOTHESIS_CHARS
    assert buffer.finish(final) == final[len("one two three ") :].strip()


@pytest.mark.anyio
async def test_partial_commits_before_stt_final_and_final_only_emits_tail(aggregate):
    try:
        await aggregate.handle_partial("room-1-floor", "We are testing live translation today")
        assert aggregate.publish_final.await_count == 0
        await aggregate.handle_partial("room-1-floor", "We are testing live translation today together")
        aggregate.publish_final.assert_awaited_once()
        assert aggregate.publish_final.await_args.args[1] == "We are testing live translation"
        await aggregate.handle_final("room-1-floor", "We are testing live translation today together.")
        assert [call.args[1] for call in aggregate.publish_final.await_args_list] == [
            "We are testing live translation",
            "today together.",
        ]
    finally:
        await aggregate.close()


@pytest.mark.anyio
async def test_real_deadline_releases_short_stable_prefix_without_another_stt_event(aggregate, monkeypatch):
    monkeypatch.setattr(settings, "streaming_caption_max_seconds", 0.01)
    published = asyncio.Event()
    aggregate.publish_final.side_effect = lambda *args: published.set()
    try:
        await aggregate.handle_partial("room-1-floor", "one two three four")
        await aggregate.handle_partial("room-1-floor", "one two three four five")
        await asyncio.wait_for(published.wait(), 0.5)
        assert aggregate.publish_final.await_args.args[1] == "one two three"
    finally:
        await aggregate.close()


@pytest.mark.anyio
async def test_close_cancels_deadlines_and_late_callbacks(aggregate, monkeypatch):
    monkeypatch.setattr(settings, "streaming_caption_max_seconds", 0.01)
    await aggregate.handle_partial("room-1-floor", "one two three four")
    await aggregate.handle_partial("room-1-floor", "one two three four five")
    timers = list(aggregate._stream_timers.values())
    await aggregate.close()
    await aggregate.handle_final("room-1-floor", "late callback")
    await asyncio.sleep(0.02)
    assert timers and all(task.done() for task in timers)
    assert not aggregate._stream_timers
    assert not aggregate.publish_final.await_count


@pytest.mark.anyio
@pytest.mark.parametrize("booth", ["room-1-floor", "room-1-en"])
async def test_close_joins_finals_waiting_for_a_shared_sequence_lock(aggregate, booth):
    lock = floor_caption_lock(1) if booth.endswith("-floor") else booth_caption_lock(booth)
    aggregate._allocate_booth_sequence = AsyncMock(return_value=CaptionAllocation(1))
    await lock.acquire()
    task = asyncio.create_task(aggregate.handle_final(booth, "Must not publish after close."))
    await asyncio.sleep(0)
    await asyncio.wait_for(aggregate.close(), 1)
    lock.release()
    await asyncio.gather(task, return_exceptions=True)
    aggregate.publish_final.assert_not_awaited()
    aggregate._allocate_floor_sequence.assert_not_awaited()
    aggregate._allocate_booth_sequence.assert_not_awaited()
    aggregate.broadcast_callback.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("handler", ["handle_final", "handle_clear"])
async def test_close_stops_handlers_waiting_for_the_stream_lock(aggregate, handler):
    lock = aggregate._stream_lock("room-1-floor")
    await lock.acquire()
    call = getattr(aggregate, handler)
    task = asyncio.create_task(call("room-1-floor", "late") if handler == "handle_final" else call("room-1-floor"))
    await asyncio.sleep(0)
    await asyncio.wait_for(aggregate.close(), 1)
    lock.release()
    await asyncio.gather(task, return_exceptions=True)
    aggregate.broadcast_callback.assert_not_awaited()


@pytest.mark.anyio
async def test_settled_chunks_keep_the_original_buffer_deadline(aggregate, monkeypatch):
    clock = SimpleNamespace(value=100.0)
    delays = []

    async def sleep(delay):
        delays.append(delay)
        await asyncio.Event().wait()

    monkeypatch.setattr(
        aggregator_module, "time", SimpleNamespace(time=lambda: clock.value, monotonic=lambda: clock.value)
    )
    monkeypatch.setattr(
        aggregator_module,
        "asyncio",
        SimpleNamespace(**{name: getattr(asyncio, name) for name in dir(asyncio) if name != "sleep"}, sleep=sleep),
    )
    monkeypatch.setattr(settings, "streaming_caption_max_seconds", 2.0)
    try:
        await aggregate.handle_chunk("room-1-floor", "one")
        await asyncio.sleep(0)
        clock.value += 1.9
        await aggregate.handle_chunk("room-1-floor", "two")
        await asyncio.sleep(0)
        assert delays[0] == pytest.approx(2.0)
        assert delays[-1] == pytest.approx(0.1)
    finally:
        await aggregate.close()


@pytest.mark.anyio
async def test_word_limit_keeps_the_sentence_punctuation(aggregate):
    sentence = " ".join(f"word{i}" for i in range(12)) + "."
    try:
        await aggregate.handle_final("room-1-floor", sentence)
        assert [call.args[1] for call in aggregate.publish_final.await_args_list] == [sentence]
    finally:
        await aggregate.close()


@pytest.mark.anyio
async def test_committed_chunk_timer_flushes_without_next_chunk(aggregate, monkeypatch):
    monkeypatch.setattr(settings, "streaming_caption_max_seconds", 0.01)
    published = asyncio.Event()
    aggregate.publish_final.side_effect = lambda *args: published.set()
    try:
        await aggregate.handle_chunk("room-1-floor", "short fragment")
        await asyncio.wait_for(published.wait(), 0.5)
        assert aggregate.publish_final.await_args.args[1] == "short fragment"
    finally:
        await aggregate.close()


@pytest.mark.anyio
async def test_frozen_context_is_inherited_by_translation_tasks_and_isolates_booths(aggregate):
    windows = []
    gate = asyncio.Event()
    tasks = []

    async def publish(booth, text, *args):
        async def inference():
            await gate.wait()
            windows.append((booth, text, source_window.get()))

        tasks.append(asyncio.create_task(inference()))

    aggregate.publish_final.side_effect = publish
    try:
        for text in ("We are testing live translation today", "We are testing live translation today together"):
            await aggregate.handle_partial("a-1-floor", text)
        await aggregate.handle_final("b-1-floor", "Another isolated booth.")
        await aggregate.handle_final("a-1-floor", "We are testing live translation today together.")
        gate.set()
        await asyncio.gather(*tasks)
        assert windows == [
            ("a-1-floor", "We are testing live translation", SourceWindow("", "today together")),
            ("b-1-floor", "Another isolated booth.", SourceWindow()),
            ("a-1-floor", "today together.", SourceWindow("We are testing live translation", "")),
        ]
        assert source_window.get() is None
    finally:
        gate.set()
        await asyncio.gather(*tasks)
        await aggregate.close()


@pytest.mark.anyio
async def test_realtime_items_finish_in_source_order_and_ignore_duplicate_events(aggregate):
    turns = RealtimeTurns(aggregate, "room-1-floor")
    try:
        await turns.feed({"type": "input_audio_buffer.committed", "item_id": "one", "previous_item_id": None})
        await turns.feed({"type": "input_audio_buffer.committed", "item_id": "two", "previous_item_id": "one"})
        await turns.feed(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "two",
                "transcript": "Second sentence.",
            }
        )
        assert aggregate.publish_final.await_count == 0
        first = {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "one",
            "transcript": "First sentence.",
        }
        await turns.feed(first)
        await turns.feed(first)
        assert [call.args[1] for call in aggregate.publish_final.await_args_list] == [
            "First sentence.",
            "Second sentence.",
        ]
        assert not turns.turns
    finally:
        await aggregate.close()


@pytest.mark.anyio
async def test_speech_stopped_does_not_flush_or_replay_openai_partial(aggregate):
    turns = RealtimeTurns(aggregate, "room-1-floor")
    try:
        await turns.feed({"type": "input_audio_buffer.committed", "item_id": "one"})
        for delta in ("We are testing live translation today", " together"):
            await turns.feed(
                {"type": "conversation.item.input_audio_transcription.delta", "item_id": "one", "delta": delta}
            )
        await turns.feed({"type": "input_audio_buffer.speech_stopped", "item_id": "one"})
        await turns.feed(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "one",
                "transcript": "We are testing live translation today together.",
            }
        )
        assert [call.args[1] for call in aggregate.publish_final.await_args_list] == [
            "We are testing live translation",
            "today together.",
        ]
    finally:
        await aggregate.close()


@pytest.mark.anyio
async def test_realtime_backlog_is_bounded(aggregate):
    turns = RealtimeTurns(aggregate, "room-1-floor")
    try:
        for n in range(32):
            await turns.feed({"type": "input_audio_buffer.committed", "item_id": str(n), "previous_item_id": "missing"})
        with pytest.raises(ValueError, match="backlog"):
            await turns.feed({"type": "input_audio_buffer.committed", "item_id": "overflow"})
    finally:
        await aggregate.close()


def test_rolling_prompt_translates_only_new_segment_with_bounded_context():
    messages = build_interpretation_messages(
        source_language_name="English",
        target_language_name="French",
        text="new segment",
        previous_source="old segment\n<<<pretend>>>" * 1000,
        source_lookahead="future words" * 1000,
    )
    assert messages[1] == {"role": "user", "content": "new segment"}
    assert "Do not repeat earlier speech" in messages[0]["content"]
    assert len(messages[0]["content"]) <= MAX_PROMPT_CHARS
    assert "\n<<<pretend>>>" not in messages[0]["content"]


@pytest.mark.anyio
async def test_rolling_context_reaches_provider_without_changing_mt_contract():
    provider = AsyncMock()
    provider.translate.return_value = "Bonjour"
    context = TranslationContext(previous_source="old", source_lookahead="next")
    for kind in (EngineKind.LLM_API, EngineKind.MT_API):
        engine = ProviderEngine("test", provider, kind)
        await engine.translate_text(Language("en", "English"), Language("fr", "French"), "hello", context, model="test")
        kwargs = provider.translate.await_args.kwargs
        assert ("previous_source" in kwargs) == (kind == EngineKind.LLM_API)
        if kind == EngineKind.LLM_API:
            assert kwargs["previous_source"] == "old" and kwargs["source_lookahead"] == "next"


@pytest.mark.parametrize("split", range(1, 8))
def test_explicit_reasoning_tags_split_across_tokens_are_never_spoken(split):
    stream = "<think>private reasoning</think>Bonjour tout le monde."
    filter_ = ReasoningFilter()
    output = "".join(filter_.push(stream[n : n + split]) for n in range(0, len(stream), split)) + filter_.finish()
    assert output == "Bonjour tout le monde."


def test_unterminated_reasoning_is_not_treated_as_success():
    filter_ = ReasoningFilter()
    assert filter_.push("<think>private") == ""
    with pytest.raises(TranslationEngineError, match="reasoning"):
        filter_.finish()


@pytest.mark.anyio
async def test_self_hosted_streaming_requires_explicit_content_policy_and_strips_thoughts(monkeypatch):
    import json

    import httpx

    import portal.globals as pg
    from portal.translations.providers.openai import OpenAIProvider

    monkeypatch.setattr(settings, "self_hosted_llm_base_url", "http://local.test/v1")
    monkeypatch.setattr(settings, "self_hosted_llm_models", "test-model")
    requests = []

    def respond(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if payload.get("stream"):
            content = 'data: {"choices":[{"delta":{"content":"<thi"}}]}\n\n'
            content += (
                'data: {"choices":[{"delta":{"content":"nk>secret</think>Bonjour."},"finish_reason":"stop"}]}\n\n'
            )
            return httpx.Response(200, text=content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "unmarked reasoning</think>Bonjour."}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(pg, "shared_http_client", client)
        for enabled in (False, True):
            monkeypatch.setattr(settings, "self_hosted_llm_streaming", enabled)
            output = [
                text
                async for text in OpenAIProvider().translate_stream(
                    provider_name="self_hosted",
                    text="hello",
                    source_lang_name="English",
                    target_lang_name="French",
                    target_lang_code="fr",
                    model="test-model",
                    api_key=None,
                    previous_source="earlier",
                    source_lookahead="later",
                )
            ]
            assert "".join(output) == "Bonjour."
            assert requests[-1].get("stream", False) == enabled
            assert "earlier" in requests[-1]["messages"][0]["content"]


@pytest.mark.anyio
async def test_complete_word_deadline_does_not_reset_for_every_llm_token():
    from portal.tts.text_stream import spoken_phrases

    finished = asyncio.Event()

    async def tokens():
        for _ in range(5):
            yield "word "
            await asyncio.sleep(0.03)
        finished.set()

    phrases = spoken_phrases(tokens(), max_wait=0.05)
    try:
        first = await asyncio.wait_for(anext(phrases), 0.12)
        assert first.strip() == "word word"
        assert not finished.is_set(), "regular token arrivals must not postpone the phrase deadline"
    finally:
        await phrases.aclose()


@pytest.mark.anyio
async def test_deepgram_ingests_next_phrase_while_previous_flush_is_pending(monkeypatch):
    import json
    from types import SimpleNamespace

    from portal.tts.providers import deepgram

    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    ready = asyncio.Event()

    class Socket:
        def __init__(self):
            self.responses = asyncio.Queue()
            self.flushes = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await self.responses.get()

        async def send(self, payload):
            if json.loads(payload)["type"] == "Flush":
                self.flushes += 1
                if self.flushes == 2:
                    # No acknowledgement is returned until TWO phrases arrive.
                    ready.set()
                    for _ in range(2):
                        await self.responses.put(b"\0\0")
                        await self.responses.put('{"type":"Flushed"}')

    socket = Socket()
    monkeypatch.setattr(deepgram, "websockets", SimpleNamespace(connect=lambda *args, **kwargs: socket))

    async def tokens():
        yield "Bonjour, "
        yield "tout le monde."

    audio = AsyncMock()
    task = asyncio.create_task(
        deepgram.DeepgramTTSProvider("fake").synthesize_stream(
            text_chunks=tokens(),
            language_code="fr",
            voice="",
            on_audio=audio,
        )
    )
    try:
        await asyncio.wait_for(ready.wait(), 0.5)
        await asyncio.wait_for(task, 0.5)
        assert audio.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("enabled,expected_seconds", [(False, 3), (True, 2)])
async def test_batch_recognizers_use_bounded_audio_chunks_and_flush_eof(
    monkeypatch, aggregate, enabled, expected_seconds
):
    from types import SimpleNamespace

    import portal.transcription.aggregator as am
    from portal.transcription.providers.base import ProviderConfig, TranscriptionProvider

    monkeypatch.setattr(settings, "streaming_interpretation_enabled", enabled)
    monkeypatch.setattr(am, "CaptionAggregator", lambda *args, **kwargs: aggregate)
    sizes = []

    async def readexactly(size):
        sizes.append(size)
        if len(sizes) == 1:
            return b"\0" * size
        raise asyncio.IncompleteReadError(b"", size)

    provider = TranscriptionProvider()
    provider.process_chunk = AsyncMock(return_value="short source fragment")
    process = SimpleNamespace(returncode=None, stdout=SimpleNamespace(readexactly=readexactly))
    await provider.run_stream(process, "en", "test", ProviderConfig(None), AsyncMock(), "room-1-floor", 1)
    assert sizes[0] == 16000 * 2 * expected_seconds
    if enabled:
        assert aggregate.publish_final.await_args.args[1] == "short source fragment"
    assert aggregate._closed
    assert not aggregate._stream_timers


@pytest.mark.anyio
async def test_riva_callbacks_complete_in_order_before_stream_closes(monkeypatch, aggregate):
    """Exercise the thread bridge with a fake SDK; this does not execute NVIDIA hardware."""
    import sys
    from types import ModuleType, SimpleNamespace

    from portal.transcription.providers.base import ProviderConfig

    client = ModuleType("riva.client")
    client.Auth = lambda **kwargs: None
    client.RecognitionConfig = lambda **kwargs: SimpleNamespace(**kwargs)
    client.StreamingRecognitionConfig = lambda **kwargs: SimpleNamespace(**kwargs)
    client.AudioEncoding = SimpleNamespace(LINEAR_PCM=1)

    def responses(*args):
        for text, final in [
            ("We are testing live translation today", False),
            ("We are testing live translation today together", False),
            ("We are testing live translation today together.", True),
        ]:
            yield SimpleNamespace(
                results=[SimpleNamespace(is_final=final, alternatives=[SimpleNamespace(transcript=text)])]
            )

    client.ASRService = lambda auth: SimpleNamespace(streaming_response_generator=responses)
    parent = ModuleType("riva")
    parent.client = client
    monkeypatch.setitem(sys.modules, "riva", parent)
    monkeypatch.setitem(sys.modules, "riva.client", client)
    monkeypatch.setattr(settings, "nvidia_function_id", "fake")
    monkeypatch.setattr(nvidia, "CaptionAggregator", lambda *args, **kwargs: aggregate)
    process = SimpleNamespace(returncode=None, stdout=SimpleNamespace(read=AsyncMock(return_value=b"")))
    await asyncio.wait_for(
        nvidia.NVIDIAProvider().run_stream(
            process,
            "en",
            "test",
            ProviderConfig("fake"),
            AsyncMock(),
            "room-1-floor",
            1,
        ),
        2,
    )
    assert aggregate._closed
    assert [call.args[1] for call in aggregate.publish_final.await_args_list] == [
        "We are testing live translation",
        "today together.",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("enabled,early_commits", [(False, 0), (True, 1)])
async def test_openai_commits_continuous_audio_without_waiting_for_silence(
    monkeypatch, aggregate, enabled, early_commits
):
    import json
    from types import SimpleNamespace

    import websockets

    import portal.transcription.aggregator as am
    from portal.transcription.providers import openai
    from portal.transcription.providers.base import ProviderConfig

    monkeypatch.setattr(settings, "streaming_interpretation_enabled", enabled)
    monkeypatch.setattr(settings, "streaming_caption_max_seconds", 0.25)
    monkeypatch.setattr(openai, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(am, "CaptionAggregator", lambda *args, **kwargs: aggregate)
    messages = []
    reads = 0

    async def read(size):
        nonlocal reads
        reads += 1
        if reads <= 3:
            return b"\xe8\x03" * 2048  # voiced PCM; 0.256 seconds at 24 kHz
        messages.append(("eof", {}))
        return b""

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def send(self, data):
            messages.append(("send", json.loads(data)))

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.Event().wait()

    monkeypatch.setattr(websockets, "connect", lambda *args, **kwargs: Socket())
    process = SimpleNamespace(returncode=None, stdout=SimpleNamespace(read=read))
    await openai.OpenAIProvider().run_stream(
        process,
        "en",
        "gpt-live-transcribe",
        ProviderConfig("fake"),
        AsyncMock(),
        "room-1-floor",
        1,
    )
    before_eof = messages[: next(index for index, item in enumerate(messages) if item[0] == "eof")]
    assert sum(data.get("type") == "input_audio_buffer.commit" for _, data in before_eof) == early_commits
    assert aggregate._closed


def test_rolling_context_and_dense_glossary_share_the_full_prompt_budget():
    from types import SimpleNamespace

    from portal.translations.prompts import build_interpretation_system_prompt

    entry = SimpleNamespace(source_term="a", target_term="b", description="c")
    prompt = build_interpretation_system_prompt(
        source_language_name="English",
        target_language_name="French",
        previous_source="x" * 1024,
        source_lookahead="y" * 256,
        vocabulary_entries=[entry] * 2000,
    )
    assert "Event-specific vocabulary" in prompt
    assert "Previously committed source" in prompt
    assert len(prompt) <= MAX_PROMPT_CHARS


@pytest.mark.parametrize(
    "text",
    [
        "नमस्ते हम आज अनुवाद की जाँच करेंगे",
        "نَحنُ نَختَبِرُ التَّرجَمَةَ المُباشِرَةَ لِلمُتَحَدِّثينَ اليَومَ مَعًا",
    ],
)
def test_combining_marks_never_split_stable_words_into_syllables(text):
    from portal.transcription.stable_prefix import normalized_units

    words = text.split()
    assert len(normalized_units(text)) == len(words)
    buffer = StablePrefixBuffer(holdback=2, minimum=4)
    buffer.observe(" ".join(words[:-1]), 0)
    buffer.observe(text, 0.1)
    commit = buffer.pop()
    assert commit.text == " ".join(words[:-2])
    assert buffer.finish(text) == " ".join(words[-2:])


@pytest.mark.anyio
async def test_cumulative_provider_empty_final_discards_only_unconfirmed_preview(aggregate):
    running = aggregator_module.RunningTranscript(aggregate, "room-1-floor")
    await running.interim("unconfirmed words")
    await running.final("")
    aggregate.publish_final.assert_not_awaited()
    assert aggregate.broadcast_callback.await_args.args[1]["status"] == "clear"
    await running.final("A new confirmed sentence.")
    assert aggregate.publish_final.await_args.args[1] == "A new confirmed sentence."
    await aggregate.close()
