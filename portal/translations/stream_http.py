"""SSE transport for append-only translation output; no retry after speech can start."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator

import httpx

from portal.translations.engine import TranslationEngineError

MAX_EVENT_CHARS = 65536


async def bounded_sse_lines(response: httpx.Response) -> AsyncIterator[str]:
    """Bound the physical event, including fields, before a line parser can buffer it."""
    pending = ""
    size = 0
    async for chunk in response.aiter_text():
        # Do not set HTTPX's chunk_size: that would hold small live events until
        # enough network bytes arrive. Slice each already available chunk instead.
        for offset in range(0, len(chunk), 4096):
            pending += chunk[offset : offset + 4096]
            while match := re.search(r"\r\n|\r|\n", pending):
                if match.group() == "\r" and match.end() == len(pending):
                    break  # A CRLF delimiter may straddle network reads.
                line, pending = pending[: match.start()], pending[match.end() :]
                size += match.end()
                if size > MAX_EVENT_CHARS:
                    raise TranslationEngineError("Translation stream event exceeds its limit")
                yield line
                if not line:
                    size = 0
            if size + len(pending) > MAX_EVENT_CHARS:
                raise TranslationEngineError("Translation stream event exceeds its limit")
    if pending:
        yield pending.removesuffix("\r")


async def sse_events(response: httpx.Response) -> AsyncIterator[dict]:
    """Parse complete SSE data events, including comments and multiline data fields."""
    data: list[str] = []
    async for line in bounded_sse_lines(response):
        if line.startswith("data:"):
            value = line[5:].removeprefix(" ")
            data.append(value)
        elif not line and data:
            raw = "\n".join(data)
            data = []
            if raw == "[DONE]":
                return
            try:
                event = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise TranslationEngineError("Malformed translation stream event") from exc
            if not isinstance(event, dict):
                raise TranslationEngineError("Translation stream event must be an object")
            if ("error" in event and event["error"] is not None) or event.get("type") == "error":
                raise TranslationEngineError("Translation provider reported a stream error")
            yield event
    if data:
        raise TranslationEngineError("Translation stream ended inside an SSE event")


async def stream_text(
    client: httpx.AsyncClient,
    endpoint: str,
    *,
    headers: dict[str, str],
    payload: dict,
    protocol: str,
) -> AsyncIterator[str]:
    """Extract spoken text only, requiring the provider's successful terminal event."""
    complete = False
    async with client.stream("POST", endpoint, headers=headers, json=payload, timeout=httpx.Timeout(10.0)) as response:
        response.raise_for_status()
        async for event in sse_events(response):
            text = None
            if protocol == "openai":
                choices = event.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue  # Usage-only events carry no choices.
                choice = choices[0]
                if not isinstance(choice, dict):
                    raise TranslationEngineError("Invalid chat stream choice")
                reason = choice.get("finish_reason")
                if reason is not None:
                    if reason != "stop":
                        raise TranslationEngineError("Translation stream did not finish normally")
                    complete = True
                delta = choice.get("delta", {})
                if not isinstance(delta, dict) or delta.get("refusal"):
                    raise TranslationEngineError("Translation stream refused the request")
                text = delta.get("content")
            elif protocol == "anthropic":
                if event.get("type") == "content_block_delta":
                    delta = event.get("delta", {})
                    if isinstance(delta, dict) and delta.get("type") == "text_delta":
                        text = delta.get("text")
                elif event.get("type") == "message_delta":
                    delta = event.get("delta", {})
                    if not isinstance(delta, dict):
                        raise TranslationEngineError("Invalid message stream delta")
                    reason = delta.get("stop_reason")
                    if reason not in (None, "end_turn", "stop_sequence"):
                        raise TranslationEngineError("Translation stream did not finish normally")
                elif event.get("type") == "message_stop":
                    complete = True
            elif protocol == "gemini":
                candidates = event.get("candidates", [])
                if not isinstance(candidates, list):
                    raise TranslationEngineError("Invalid Gemini stream candidates")
                if candidates:
                    candidate = candidates[0]
                    if not isinstance(candidate, dict):
                        raise TranslationEngineError("Invalid Gemini stream candidate")
                    reason = candidate.get("finishReason")
                    if reason is not None:
                        if reason != "STOP":
                            raise TranslationEngineError("Translation stream did not finish normally")
                        complete = True
                    content = candidate.get("content", {})
                    if not isinstance(content, dict):
                        raise TranslationEngineError("Invalid Gemini stream content")
                    parts = content.get("parts", [])
                    if not isinstance(parts, list) or any(not isinstance(part, dict) for part in parts):
                        raise TranslationEngineError("Invalid Gemini stream parts")
                    if any("text" in part and not isinstance(part["text"], str) for part in parts):
                        raise TranslationEngineError("Gemini text delta must be a string")
                    text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
            else:
                raise ValueError("Unknown translation stream protocol")
            if text is not None:
                if not isinstance(text, str):
                    raise TranslationEngineError("Translation text delta must be a string")
                if text:
                    yield text
    if not complete:
        raise TranslationEngineError("Translation stream ended without a completion event")
