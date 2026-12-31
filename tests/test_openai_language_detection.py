"""Tests for OpenAI transcription language detection and parameter handling."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
import websockets

from portal.live_demo import AudioPipe
from portal.transcription.providers import openai as openai_provider
from portal.transcription.providers.base import ProviderConfig


class _FakeOpenAISocket:
    def __init__(self, sent_messages: list[dict[str, object]]) -> None:
        self._sent_messages = sent_messages

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def send(self, raw: str) -> None:
        self._sent_messages.append(json.loads(raw))

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Future()


@pytest.mark.anyio
@pytest.mark.parametrize("language", [None, "", "   ", "floor"])
async def test_openai_process_chunk_omits_unset_language(monkeypatch, language):
    sent_payloads: list[dict[str, object]] = []

    async def fake_post(_url, *, headers=None, files=None, data=None):
        sent_payloads.append(dict(data))
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"text": "hello world"}
        return resp

    client = MagicMock()
    client.post = AsyncMock(side_effect=fake_post)
    monkeypatch.setattr(openai_provider, "get_http_client", lambda: client)

    result = await openai_provider.OpenAIProvider().process_chunk(
        b"\x00" * 1600,
        language,
        "whisper-1",
        ProviderConfig(api_key="sk-test"),
    )

    assert result == "hello world"
    assert sent_payloads == [{"model": "whisper-1"}]


@pytest.mark.anyio
async def test_openai_process_chunk_preserves_explicit_language(monkeypatch):
    sent_payloads: list[dict[str, object]] = []

    async def fake_post(_url, *, headers=None, files=None, data=None):
        sent_payloads.append(dict(data))
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"text": "bonjour"}
        return resp

    client = MagicMock()
    client.post = AsyncMock(side_effect=fake_post)
    monkeypatch.setattr(openai_provider, "get_http_client", lambda: client)

    result = await openai_provider.OpenAIProvider().process_chunk(
        b"\x00" * 1600,
        "fr",
        "whisper-1",
        ProviderConfig(api_key="sk-test", terms=("VoxBento",)),
    )

    assert result == "bonjour"
    assert sent_payloads == [{"model": "whisper-1", "language": "fr", "prompt": "VoxBento"}]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("language", "expected_language"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("floor", None),
        ("en", "en"),
    ],
)
async def test_openai_process_chunk_prompt_retry_preserves_language_handling(monkeypatch, language, expected_language):
    sent_payloads: list[dict[str, object]] = []

    async def fake_post(_url, *, headers=None, files=None, data=None):
        sent_payloads.append(dict(data))
        resp = MagicMock()
        if len(sent_payloads) == 1:
            resp.status_code = 400
            resp.raise_for_status = MagicMock()
        else:
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            resp.json.return_value = {"text": "retried"}
        return resp

    client = MagicMock()
    client.post = AsyncMock(side_effect=fake_post)
    monkeypatch.setattr(openai_provider, "get_http_client", lambda: client)

    result = await openai_provider.OpenAIProvider().process_chunk(
        b"\x00" * 1600,
        language,
        "whisper-1",
        ProviderConfig(api_key="sk-test", terms=("Eventyay",)),
    )

    assert result == "retried"
    expected_base = {"model": "whisper-1"}
    if expected_language:
        expected_base["language"] = expected_language
    assert sent_payloads == [
        {**expected_base, "prompt": "Eventyay"},
        expected_base,
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model", "language", "expected_transcription"),
    [
        ("gpt-realtime-whisper", None, {"model": "gpt-realtime-whisper"}),
        ("gpt-realtime-whisper", "", {"model": "gpt-realtime-whisper"}),
        ("gpt-realtime-whisper", "   ", {"model": "gpt-realtime-whisper"}),
        ("gpt-realtime-whisper", "floor", {"model": "gpt-realtime-whisper"}),
        ("gpt-realtime-whisper", "en", {"model": "gpt-realtime-whisper", "language": "en"}),
        ("gpt-live-transcribe", None, {"model": "gpt-live-transcribe"}),
        ("gpt-live-transcribe", "", {"model": "gpt-live-transcribe"}),
        ("gpt-live-transcribe", "   ", {"model": "gpt-live-transcribe"}),
        ("gpt-live-transcribe", "floor", {"model": "gpt-live-transcribe"}),
        ("gpt-live-transcribe", "en", {"model": "gpt-live-transcribe", "languages": ["en"]}),
    ],
)
async def test_openai_run_stream_realtime_language_payload(monkeypatch, model, language, expected_transcription):
    sent_messages: list[dict[str, object]] = []

    def fake_connect(_url, **_kwargs):
        return _FakeOpenAISocket(sent_messages)

    monkeypatch.setattr(websockets, "connect", fake_connect)
    monkeypatch.setattr(openai_provider, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.01)

    pipe = AudioPipe()
    pipe.write(b"\x01\x01" * 3000)
    pipe.close()

    async def broadcast(*_):
        pass

    await asyncio.wait_for(
        openai_provider.OpenAIProvider().run_stream(
            pipe,
            language,
            model,
            ProviderConfig(api_key="sk-test"),
            broadcast,
            "booth",
        ),
        2,
    )

    session_updates = [msg for msg in sent_messages if msg.get("type") == "session.update"]
    assert len(session_updates) == 1
    assert session_updates[0]["session"]["audio"]["input"]["transcription"] == expected_transcription
