from __future__ import annotations

import asyncio
from unittest.mock import patch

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

    async def test_forced_finalization_at_15_seconds_partial(self):
        """Utterances lasting >= 15 seconds should force-finalize in handle_partial."""
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        with patch("portal.transcription.aggregator.time.time", side_effect=[1000.0, 1000.0, 1015.0, 1015.0]):
            await aggregator.handle_partial("booth-1", "hello")
            await aggregator.handle_partial("booth-1", "hello world")

        finals = [msg for bid, msg in received if msg.get("status") == "final"]
        assert len(finals) == 1
        assert finals[0]["text"] == "hello world"

    async def test_forced_finalization_at_15_seconds_chunk(self):
        """Utterances lasting >= 15 seconds should force-finalize in handle_chunk."""
        received = []

        async def fake_callback(booth_id, message):
            await collect_broadcasts(booth_id, message, received)

        aggregator = CaptionAggregator(fake_callback)
        with patch("portal.transcription.aggregator.time.time", side_effect=[2000.0, 2000.0, 2015.0, 2015.0]):
            await aggregator.handle_chunk("booth-1", "hello")
            await aggregator.handle_chunk("booth-1", "world")

        finals = [msg for bid, msg in received if msg.get("status") == "final"]
        assert len(finals) == 1
        assert finals[0]["text"] == "hello world"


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
    assert [f.text for f in stream.pending_finals] == ["This is a full sentence."]
    assert stream.current_utterance == "And more"

    release.set()
    await aggregator.handle_clear("b")
    finals = [m for m in received if m["status"] == "final"]
    # The recovered final keeps its own boundary: it is not merged with the words after it.
    assert [m["text"] for m in finals] == ["This is a full sentence.", "And more"]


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
    assert [f.text for f in aggregator.states["b"].pending_finals] == ["Important sentence"]
    assert aggregator.states["b"].current_utterance == ""


@pytest.mark.anyio
async def test_newer_pending_words_are_shown_after_an_older_final():
    """After a final publishes, the booth's current words are shown, never an older snapshot."""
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

    assert [m["text"] for m in received if m["status"] == "partial"] == ["And more words arriving now"] * 2
    assert [m["status"] for m in received][-2:] == ["final", "partial"]
    assert received[-1]["text"] == "And more words arriving now"


@pytest.mark.anyio
async def test_every_unpublished_final_in_a_batch_is_kept_in_order():
    """If the first of two finals from one chunk fails, both stay pending, in order."""
    long_remainder = " ".join(f"w{n}" for n in range(55))

    async def callback(booth_id, message):
        if message["status"] == "final":
            raise ConnectionError("socket closed")

    aggregator = CaptionAggregator(callback)
    with pytest.raises(ConnectionError):
        await aggregator.handle_chunk("b", f"This is a full sentence. {long_remainder}")
    stream = aggregator.states["b"]
    assert [f.text for f in stream.pending_finals] == ["This is a full sentence.", long_remainder]
    assert stream.current_utterance == ""


async def _fail_first_finals(count: int):
    """A broadcast callback whose first ``count`` final publications fail; returns it and its logs."""
    attempts: list[dict] = []
    received: list[dict] = []

    async def callback(booth_id, message):
        if message["status"] == "final" and len(attempts) < count:
            attempts.append(message)
            raise ConnectionError("socket closed")
        received.append(message)

    return callback, attempts, received


@pytest.mark.anyio
@pytest.mark.parametrize("update", ["handle_partial", "handle_interim"])
async def test_failed_final_survives_a_new_interim_update(update):
    """A failed final is delivered unchanged, before the next interim caption, which cannot overwrite it."""
    callback, attempts, received = await _fail_first_finals(1)
    aggregator = CaptionAggregator(callback)
    with pytest.raises(ConnectionError):
        await aggregator.handle_final("b", "Important sentence")

    await getattr(aggregator, update)("b", "new words")

    assert [(m["status"], m["text"]) for m in received] == [("final", "Important sentence"), ("partial", "new words")]
    final, partial = received
    assert final["segment_id"] == attempts[0]["segment_id"]
    assert partial["segment_id"] != final["segment_id"]
    assert not aggregator.states["b"].pending_finals


@pytest.mark.anyio
async def test_recovered_finals_keep_their_order_boundaries_and_identities():
    """Two finals that failed together are retried in order, each with its own text and segment ID."""
    long_remainder = " ".join(f"w{n}" for n in range(55))
    callback, attempts, received = await _fail_first_finals(1)
    aggregator = CaptionAggregator(callback)
    with pytest.raises(ConnectionError):
        await aggregator.handle_chunk("b", f"This is a full sentence. {long_remainder}")
    queued = list(aggregator.states["b"].pending_finals)

    await aggregator.handle_partial("b", "next speaker words")

    finals = [m for m in received if m["status"] == "final"]
    assert [m["text"] for m in finals] == ["This is a full sentence.", long_remainder]
    assert [m["segment_id"] for m in finals] == [q.segment_id for q in queued]
    assert finals[0]["segment_id"] == attempts[0]["segment_id"]
    assert len({m["segment_id"] for m in finals}) == 2
    assert received[-1] == {**received[-1], "status": "partial", "text": "next speaker words"}


@pytest.mark.anyio
async def test_a_failed_final_is_published_before_a_newer_final():
    """A newer final never overtakes one that is waiting to be retried."""
    callback, _, received = await _fail_first_finals(1)
    aggregator = CaptionAggregator(callback)
    with pytest.raises(ConnectionError):
        await aggregator.handle_final("b", "First sentence")
    await aggregator.handle_final("b", "Second sentence")
    assert [m["text"] for m in received if m["status"] == "final"] == ["First sentence", "Second sentence"]


@pytest.mark.anyio
async def test_a_partial_that_waited_for_a_retry_does_not_overwrite_newer_text():
    """A partial-only batch that waited while an older final was retried shows the current text, not its own."""
    received: list[dict] = []
    final_attempts = 0
    started, release = asyncio.Event(), asyncio.Event()

    async def callback(booth_id, message):
        nonlocal final_attempts
        if message["status"] == "final":
            final_attempts += 1
            if final_attempts == 1:
                raise ConnectionError("socket closed")
            started.set()
            await release.wait()
        received.append(message)

    aggregator = CaptionAggregator(callback)
    with pytest.raises(ConnectionError):
        await aggregator.handle_final("b", "Failed sentence")
    older = asyncio.create_task(aggregator.handle_partial("b", "older words"))
    await asyncio.wait_for(started.wait(), 5)
    await aggregator.handle_partial("b", "newer words")
    release.set()
    await older

    assert [(m["status"], m["text"]) for m in received] == [
        ("partial", "newer words"),
        ("final", "Failed sentence"),
        ("partial", "newer words"),
    ]


@pytest.mark.anyio
async def test_a_retried_final_keeps_its_sequence_number():
    """Listeners key finals by sequence, so a retry must not allocate a new one and show the caption twice."""
    callback, attempts, received = await _fail_first_finals(1)
    aggregator = CaptionAggregator(callback)
    with pytest.raises(ConnectionError):
        await aggregator.handle_final("b", "First sentence")
    await aggregator.handle_final("b", "Second sentence")

    finals = [m for m in received if m["status"] == "final"]
    assert attempts[0]["seq"] == 1
    assert [(m["text"], m["seq"]) for m in finals] == [("First sentence", 1), ("Second sentence", 2)]
    assert not aggregator._allocations


@pytest.mark.anyio
async def test_a_forced_cut_that_fails_is_not_queued_twice_by_the_provider_final():
    """RunningTranscript records a forced cut once it is queued, so the later provider final adds nothing."""
    from portal.transcription.aggregator import RunningTranscript

    words = " ".join(f"w{n}" for n in range(55))
    callback, _, received = await _fail_first_finals(1)
    aggregator = CaptionAggregator(callback)
    running = RunningTranscript(aggregator, "b")
    with pytest.raises(ConnectionError):
        await running.interim(words)
    await running.final(words)

    assert [m["text"] for m in received if m["status"] == "final"] == [words]
