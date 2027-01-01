"""Bounded spoken phrases from append-only translation tokens."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable

BOUNDARY = re.compile(r"[。！？、，；：]|[.!?,;:]\s")


def phrase_end(text: str, *, max_words: int = 8, max_chars: int = 96) -> int | None:
    """Prefer punctuation; otherwise commit whole words or a bounded unspaced run."""
    candidates = []
    match = BOUNDARY.search(text)
    if match and match.end() <= max_chars:
        candidates.append(match.end())
    words = list(re.finditer(r"\S+\s+", text))
    if len(words) >= max_words and words[max_words - 1].end() <= max_chars:
        candidates.append(words[max_words - 1].end())
    if len(text) >= max_chars:
        fitting = [word.end() for word in words if word.end() <= max_chars]
        candidates.append(fitting[-1] if fitting else max_chars)
    return min(candidates) if candidates else None


async def spoken_phrases(
    chunks: AsyncIterator[str], *, max_wait: float = 0.5, on_lookahead: Callable[[str], None] | None = None
) -> AsyncIterator[str]:
    """Release complete words on a deadline without cancelling a provider's token read."""
    iterator = aiter(chunks)
    pending: asyncio.Task | None = None
    buffer = ""
    deadline: float | None = None
    loop = asyncio.get_running_loop()
    try:
        while True:
            if pending is None:
                pending = asyncio.create_task(anext(iterator))
            try:
                timeout = max(0.0, deadline - loop.time()) if deadline is not None else None
                chunk = await asyncio.wait_for(asyncio.shield(pending), timeout)
                pending = None
            except TimeoutError:
                # A token can end halfway through a word. Keep that tail until the
                # next token (or end of stream), rather than speaking it twice.
                match = re.search(r"\s+(?=\S*$)", buffer)
                if match:
                    phrase, buffer = buffer[: match.end()], buffer[match.end() :]
                    if phrase.strip():
                        if on_lookahead is not None:
                            on_lookahead(buffer)
                        yield phrase
                deadline = loop.time() + max_wait if buffer else None
                continue
            except StopAsyncIteration:
                pending = None
                break
            buffer += chunk
            if buffer and deadline is None:
                deadline = loop.time() + max_wait
            while (end := phrase_end(buffer)) is not None:
                phrase, buffer = buffer[:end], buffer[end:]
                if phrase.strip():
                    if on_lookahead is not None:
                        on_lookahead(buffer)
                    yield phrase
                deadline = loop.time() + max_wait if buffer else None
        if buffer.strip():
            if on_lookahead is not None:
                on_lookahead("")
            yield buffer
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        if isinstance(iterator, AsyncGenerator):
            await iterator.aclose()
