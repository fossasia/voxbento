from __future__ import annotations

import asyncio

import pytest

from portal.transcription.aggregator import CaptionAggregator


async def collect_broadcasts(booth_id, message, received: list):
    received.append((booth_id, message))


@pytest.mark.anyio
class TestCaptionAggregator:
    async def test_handle_partial_emits_partial_status(self):
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        await aggregator.handle_partial("booth-1", "Hello world")

        assert len(received) == 1
        assert received[0][0] == "booth-1"
        assert received[0][1]["status"] == "partial"
        assert received[0][1]["text"] == "Hello world"
        assert received[0][1]["segment_id"]

    async def test_handle_partial_ignores_whitespace_only_text(self):
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        await aggregator.handle_partial("booth-1", "   ")

        assert len(received) == 0

    async def test_handle_chunk_splits_on_sentence_boundary(self):
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        await aggregator.handle_chunk("booth-1", "This is a very long sentence that has more than ten words. Goodbye.")

        # Expect at least one 'final' with text 'This is a very long sentence that has more than ten words.'
        finals = [msg for bid, msg in received if msg.get("status") == "final"]
        assert len(finals) >= 1
        assert finals[0]["text"] == "This is a very long sentence that has more than ten words."

    async def test_handle_chunk_no_sentence_boundary_emits_partial(self):
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        await aggregator.handle_chunk("booth-1", "Hello world without ending")

        partials = [msg for bid, msg in received if msg.get("status") == "partial"]
        assert len(partials) >= 1

    async def test_handle_final_resets_state(self):
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        await aggregator.handle_partial("b", "some text")
        await aggregator.handle_final("b", "some text")

        assert aggregator.states["b"].current_utterance == ""
        assert aggregator.states["b"].current_word_count == 0

    async def test_handle_final_emits_final_status(self):
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        await aggregator.handle_final("booth-1", "Some finalized text")

        finals = [msg for bid, msg in received if msg.get("status") == "final"]
        assert len(finals) == 1

    async def test_forced_finalization_at_50_words(self):
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        text = " ".join(["word"] * 50)
        await aggregator.handle_partial("b", text)

        finals = [msg for bid, msg in received if msg.get("status") == "final"]
        assert len(finals) >= 1

    async def test_multi_booth_state_isolation(self):
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        await aggregator.handle_partial("booth-A", "text A")
        await aggregator.handle_partial("booth-B", "text B")

        assert aggregator.states["booth-A"].current_utterance == "text A"
        assert aggregator.states["booth-B"].current_utterance == "text B"

    async def test_handle_clear_finalizes_pending_partial(self):
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        await aggregator.handle_partial("b", "in progress")

        # clear before clearing received list, so it has 1 message so far
        received.clear()

        await aggregator.handle_clear("b")

        finals = [msg for bid, msg in received if msg.get("status") == "final"]
        assert len(finals) == 1
        assert finals[0]["text"] == "in progress"

    async def test_handle_chunk_splits_short_sentence_at_5_word_boundary(self):
        """Sentences with >= 5 words should trigger finalization (lowered from 10)."""
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        # "Thank you so much everyone." has 5 words and ends with a period.
        # Under the old 10-word threshold this would NOT finalize; under the
        # new 5-word threshold it MUST finalize.
        await aggregator.handle_chunk("booth-1", "Thank you so much everyone.")

        finals = [msg for bid, msg in received if msg.get("status") == "final"]
        assert len(finals) >= 1
        assert "Thank you so much everyone." in finals[0]["text"]

    async def test_handle_chunk_does_not_split_very_short_sentence(self):
        """Sentences with < 5 words should not trigger finalization from handle_chunk."""
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        # "Hi there." has only 2 words — should remain as partial, not finalize.
        await aggregator.handle_chunk("booth-1", "Hi there.")

        finals = [msg for bid, msg in received if msg.get("status") == "final"]
        assert len(finals) == 0


@pytest.mark.anyio
async def test_cancelled_final_publication_keeps_the_caption_pending():
    """A publish cancelled mid-way (e.g. a provider reconnect) must not lose the finished sentence."""
    received = []
    started, release = asyncio.Event(), asyncio.Event()

    async def callback(booth_id, message):
        if message["status"] == "final" and not release.is_set():
            started.set()
            await release.wait()
        received.append(message)

    aggregator = CaptionAggregator(callback)
    task = asyncio.create_task(aggregator.handle_chunk("b", "This is a full sentence. And more"))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    stream = aggregator.states["b"]
    assert stream.current_utterance == "This is a full sentence. And more"

    release.set()
    await aggregator.handle_clear("b")
    finals = [m for m in received if m["status"] == "final"]
    assert [m["text"] for m in finals] == ["This is a full sentence. And more"]


@pytest.mark.anyio
async def test_failed_final_publication_keeps_the_caption_pending():
    """A broadcast error during a final leaves its words pending, as before the CaptionStream split."""
    fail = True

    async def callback(booth_id, message):
        if message["status"] == "final" and fail:
            raise ConnectionError("socket closed")

    aggregator = CaptionAggregator(callback)
    with pytest.raises(ConnectionError):
        await aggregator.handle_final("b", "Important sentence")
    assert aggregator.states["b"].current_utterance == "Important sentence"


@pytest.mark.anyio
async def test_stale_partial_does_not_overwrite_newer_state():
    """When another handler updates a booth during a final's publication, the older partial is dropped."""
    received = []
    started, release = asyncio.Event(), asyncio.Event()

    async def callback(booth_id, message):
        if message["status"] == "final" and not release.is_set():
            started.set()
            await release.wait()
        received.append(message)

    aggregator = CaptionAggregator(callback)
    first = asyncio.create_task(aggregator.handle_chunk("b", "This is a full sentence. And more"))
    await asyncio.wait_for(started.wait(), 5)
    await aggregator.handle_chunk("b", "words arriving now")
    release.set()
    await first

    partials = [m["text"] for m in received if m["status"] == "partial"]
    assert partials == ["And more words arriving now"]
