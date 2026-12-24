"""Unit tests for CaptionStream: caption splitting with no database, sockets or event loop."""

from __future__ import annotations

import itertools

import pytest

from portal.transcription.caption_stream import (
    MAX_CAPTION_WORDS,
    CaptionStream,
    ClearCaption,
    FinalCaption,
    PartialCaption,
)


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def stream(clock: FakeClock) -> CaptionStream:
    ids = (f"seg-{n}" for n in itertools.count(1))
    return CaptionStream(clock=clock, new_segment_id=lambda: next(ids))


def words(count: int) -> str:
    return " ".join(f"w{n}" for n in range(count))


# ── chunk ─────────────────────────────────────────────────────────────────────


def test_chunk_without_sentence_end_is_partial(stream):
    assert stream.chunk("hello there") == [PartialCaption("hello there", "seg-1")]
    assert stream.chunk("my friend") == [PartialCaption("hello there my friend", "seg-1")]


def test_chunk_splits_sentence_and_keeps_remainder_in_new_segment(stream, clock):
    events = stream.chunk("This is a full sentence. And more")
    assert events == [
        FinalCaption("This is a full sentence.", "seg-1", clock.now),
        PartialCaption("And more", "seg-2"),
    ]
    assert stream.current_utterance == "And more"


def test_chunk_clears_screen_when_sentence_leaves_nothing(stream, clock):
    events = stream.chunk("This is a full sentence.")
    assert events == [FinalCaption("This is a full sentence.", "seg-1", clock.now), ClearCaption()]
    assert stream.current_utterance == ""


def test_short_sentence_is_not_split_off(stream):
    assert stream.chunk("Yes. Okay") == [PartialCaption("Yes. Okay", "seg-1")]


def test_short_sentences_are_merged_until_five_words(stream, clock):
    events = stream.chunk("Yes. I agree. Totally right.")
    assert events[0] == FinalCaption("Yes. I agree. Totally right.", "seg-1", clock.now)


def test_only_first_qualifying_sentence_is_split_per_chunk(stream):
    events = stream.chunk("One two three four five. Six seven eight nine ten.")
    assert [type(e) for e in events] == [FinalCaption, PartialCaption]
    assert events[1].text == "Six seven eight nine ten."


def test_default_word_limit_is_fifty():
    assert MAX_CAPTION_WORDS == 50
    assert CaptionStream().max_words == 50


def test_chunk_below_word_limit_stays_partial(stream):
    assert stream.chunk(words(49)) == [PartialCaption(words(49), "seg-1")]


def test_chunk_forces_final_at_word_limit(stream, clock):
    assert stream.chunk(words(50)) == [FinalCaption(words(50), "seg-1", clock.now)]
    assert stream.current_utterance == ""


def test_chunk_forces_final_after_time_limit(stream, clock):
    stream.chunk("slow speaker")
    clock.now += 15.0
    events = stream.chunk("keeps going")
    assert events == [FinalCaption("slow speaker keeps going", "seg-1", 1000.0)]


def test_remainder_does_not_inherit_finished_sentence_age(stream, clock):
    stream.chunk("A sentence that started long")
    clock.now += 14.0
    stream.chunk("ago ended here. remainder")
    clock.now += 2.0
    # 16 s since the first sentence opened, but only 2 s since the remainder did.
    assert stream.chunk("continues") == [PartialCaption("remainder continues", "seg-2")]


@pytest.mark.parametrize("blank", ["", "   ", "\n"])
def test_blank_input_produces_nothing(stream, blank):
    assert stream.chunk(blank) == []
    assert stream.partial(blank) == []
    assert stream.interim(blank) == []
    assert stream.current_utterance == ""


# ── partial / interim ─────────────────────────────────────────────────────────


def test_partial_replaces_rather_than_appends(stream):
    stream.partial("hello")
    assert stream.partial("hello world") == [PartialCaption("hello world", "seg-1")]


def test_partial_forces_final_at_word_limit(stream, clock):
    assert stream.partial(words(50)) == [FinalCaption(words(50), "seg-1", clock.now)]
    assert stream.segment_id == "seg-2"


def test_partial_can_stay_open_past_limits(stream, clock):
    assert stream.partial(words(MAX_CAPTION_WORDS), finalize_on_limit=False)[0] == PartialCaption(
        words(MAX_CAPTION_WORDS), "seg-1"
    )
    clock.now += 60.0
    assert isinstance(stream.partial("more", finalize_on_limit=False)[0], PartialCaption)


def test_interim_previews_without_keeping_text(stream):
    stream.chunk("settled words")
    assert stream.interim("maybe these") == [PartialCaption("settled words maybe these", "seg-1")]
    assert stream.current_utterance == "settled words"


# ── finish / clear / reset ────────────────────────────────────────────────────


def test_clear_finishes_pending_words(stream, clock):
    stream.chunk("unfinished thought")
    assert stream.clear() == [FinalCaption("unfinished thought", "seg-1", clock.now)]


def test_clear_strips_padding_from_pending_partial(stream, clock):
    stream.partial("  padded words  ")
    assert stream.clear() == [FinalCaption("padded words", "seg-1", clock.now)]


def test_clear_with_nothing_pending_clears_screen(stream):
    assert stream.clear() == [ClearCaption()]


def test_clear_can_skip_empty_clear_event(stream):
    assert stream.clear(emit_clear=False) == []
    stream.chunk("pending words")
    assert isinstance(stream.clear(emit_clear=False)[0], FinalCaption)


def test_finish_prefers_given_text_and_opens_new_segment(stream):
    stream.chunk("pending")
    event = stream.finish("explicit text")
    assert event is not None and event.text == "explicit text" and event.segment_id == "seg-1"
    assert stream.current_utterance == "" and stream.segment_id == "seg-2"


def test_finish_with_nothing_returns_none(stream):
    assert stream.finish() is None
    assert stream.segment_id == "seg-1"


def test_finish_without_pending_text_reports_zero_start(stream):
    event = stream.finish("out of nowhere")
    assert event is not None and event.started_at == 0.0


def test_reset_drops_pending_text(stream):
    stream.chunk("to be discarded")
    stream.reset()
    assert stream.current_utterance == "" and stream.current_word_count == 0
    assert stream.segment_id == "seg-2"


def test_restore_keeps_a_final_apart_from_the_open_caption(stream, clock):
    final, *_ = stream.chunk("This is a full sentence. And more")
    stream.restore(final)
    assert stream.current_utterance == "And more"
    assert list(stream.pending_finals) == [final]
    # New partial text replaces only the open caption, never the restored final.
    stream.partial("completely new words")
    assert list(stream.pending_finals) == [FinalCaption("This is a full sentence.", "seg-1", clock.now)]


def test_restore_puts_a_final_back_in_front_of_later_ones(stream):
    first, second = stream.finish("first caption"), stream.finish("second caption")
    assert first is not None and second is not None
    stream.queue_final(first)
    stream.queue_final(second)
    taken = stream.next_final()
    assert taken == first
    stream.restore(taken)
    assert [stream.next_final(), stream.next_final(), stream.next_final()] == [first, second, None]


def test_reset_keeps_pending_finals_and_discard_drops_them(stream):
    final = stream.finish("waiting for delivery")
    assert final is not None
    stream.queue_final(final)
    stream.chunk("open words")
    stream.reset()
    assert stream.current_utterance == "" and list(stream.pending_finals) == [final]
    stream.chunk("more open words")
    stream.discard()
    assert stream.current_utterance == "" and not stream.pending_finals


# ── configuration ─────────────────────────────────────────────────────────────


def _configured(clock, **limits) -> CaptionStream:
    ids = (f"seg-{n}" for n in itertools.count(1))
    return CaptionStream(clock=clock, new_segment_id=lambda: next(ids), **limits)


def test_configured_sentence_minimum(clock):
    assert _configured(clock, min_sentence_words=1).chunk("Hi. there")[0] == FinalCaption("Hi.", "seg-1", clock.now)


def test_configured_word_limit_is_exact(clock):
    stream = _configured(clock, max_words=3)
    assert stream.chunk("one two") == [PartialCaption("one two", "seg-1")]
    assert stream.chunk("three") == [FinalCaption("one two three", "seg-1", clock.now)]


def test_configured_time_limit(clock):
    stream = _configured(clock, max_seconds=2.0)
    assert stream.chunk("x") == [PartialCaption("x", "seg-1")]
    clock.now += 2.0
    assert stream.chunk("y") == [FinalCaption("x y", "seg-1", clock.now - 2.0)]


def test_full_sentence_leaves_no_start_time(stream):
    stream.chunk("This is a full sentence.")
    assert stream.utterance_start_time == 0.0
    event = stream.finish("Next")
    assert event is not None and event.started_at == 0.0


def test_events_are_immutable(stream):
    event = stream.chunk("hello")[0]
    with pytest.raises(AttributeError):
        event.text = "changed"  # type: ignore[misc]
