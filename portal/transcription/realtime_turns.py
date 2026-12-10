"""Order realtime transcription items before committing speech to the pipeline."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from portal.transcription.aggregator import CaptionAggregator


@dataclass(slots=True)
class RecognitionTurn:
    previous: str | None = None
    registered: bool = False
    partial: str = ""
    published: str = ""
    final: str | None = None
    failed: bool = False


class RealtimeTurns:
    """Completion events may arrive in a different order from committed audio.

    Only the active item's hypotheses reach the aggregator. Later completed items
    wait for their predecessor; repeated events never replay an already spoken item.
    A missing predecessor or oversized session fails closed instead of guessing order.
    """

    def __init__(self, aggregator: CaptionAggregator, booth_id: str) -> None:
        self.aggregator = aggregator
        self.booth_id = booth_id
        self.turns: dict[str, RecognitionTurn] = {}
        self.released: deque[str] = deque(maxlen=128)
        self.previous: str | None = None

    async def feed(self, data: dict) -> None:
        kind = data.get("type", "")
        if not isinstance(kind, str) or kind not in {
            "input_audio_buffer.committed",
            "conversation.item.input_audio_transcription.delta",
            "conversation.item.input_audio_transcription.completed",
            "conversation.item.input_audio_transcription.failed",
        }:
            return
        item = data.get("item_id")
        if not isinstance(item, str) or not item or item in self.released:
            return
        if item not in self.turns and len(self.turns) >= 32:
            raise ValueError("Realtime transcription item backlog exceeded")
        turn = self.turns.setdefault(item, RecognitionTurn())
        if kind == "input_audio_buffer.committed":
            turn.previous = data.get("previous_item_id")
            turn.registered = True
        elif kind.endswith(".delta"):
            delta = data.get("delta", "")
            if isinstance(delta, str):
                if len(turn.partial) + len(delta) > 16384:
                    raise ValueError("Realtime transcription item exceeded text limit")
                turn.partial += delta
        elif kind.endswith(".completed"):
            final = data.get("transcript", "")
            if not isinstance(final, str) or len(final) > 16384:
                raise ValueError("Invalid realtime final transcription")
            turn.final = final
        else:
            turn.failed = True
        await self._drain()

    async def _drain(self) -> None:
        while True:
            ready = [
                (item, turn) for item, turn in self.turns.items() if turn.registered and turn.previous == self.previous
            ]
            if not ready:
                return
            if len(ready) != 1:
                raise ValueError("Ambiguous realtime transcription item order")
            item, turn = ready[0]
            if turn.failed:
                await self.aggregator.handle_clear(self.booth_id, broadcast_if_empty=False, confirmed_only=True)
            elif turn.final is not None:
                await self.aggregator.handle_final(self.booth_id, turn.final)
            else:
                if turn.partial and turn.partial != turn.published:
                    turn.published = turn.partial
                    await self.aggregator.handle_partial(self.booth_id, turn.partial, finalize_on_limit=False)
                return
            del self.turns[item]
            self.released.append(item)
            self.previous = item
