"""Tests for ElevenLabs realtime language detection."""

from __future__ import annotations

import asyncio
import json
from urllib.parse import parse_qs, urlsplit

import pytest
import websockets

from portal.live_demo import AudioPipe
from portal.transcription.providers import elevenlabs
from portal.transcription.providers.base import ProviderConfig


class _FakeElevenLabsSocket:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def send(self, _raw):
        return None

    async def recv(self):
        return json.dumps({"message_type": "session_started"})

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Future()


@pytest.mark.parametrize("language", [None, "", "floor"])
def test_elevenlabs_realtime_url_omits_unset_language(language):
    url = elevenlabs.build_realtime_url("scribe_v2_realtime", language)
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    assert "language_code" not in query
    assert "language_code=" not in url
    assert query == {
        "model_id": ["scribe_v2_realtime"],
        "audio_format": ["pcm_16000"],
        "commit_strategy": ["vad"],
    }


@pytest.mark.parametrize("language", ["en", "zh-TW"])
def test_elevenlabs_realtime_url_preserves_explicit_language(language):
    url = elevenlabs.build_realtime_url("scribe_v2_realtime", language)
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    assert query == {
        "model_id": ["scribe_v2_realtime"],
        "language_code": [language],
        "audio_format": ["pcm_16000"],
        "commit_strategy": ["vad"],
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("language", "expected_language"),
    [
        (None, None),
        ("", None),
        ("floor", None),
        ("en", "en"),
        ("zh-TW", "zh-TW"),
    ],
)
async def test_elevenlabs_run_stream_builds_realtime_url_for_language(monkeypatch, language, expected_language):
    captured_urls: list[str] = []

    def fake_connect(url, **_kwargs):
        captured_urls.append(url)
        return _FakeElevenLabsSocket()

    monkeypatch.setattr(websockets, "connect", fake_connect)
    monkeypatch.setattr(elevenlabs, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.01)

    pipe = AudioPipe()
    pipe.write(b"\x01\x01" * 3000)
    pipe.close()

    async def broadcast(*_):
        pass

    await asyncio.wait_for(
        elevenlabs.ElevenLabsProvider().run_stream(
            pipe, language, "scribe_v2_realtime", ProviderConfig("key"), broadcast, "booth"
        ),
        2,
    )

    assert len(captured_urls) == 1
    query = parse_qs(urlsplit(captured_urls[0]).query, keep_blank_values=True)
    assert query.get("language_code") == ([expected_language] if expected_language else None)
    assert query["model_id"] == ["scribe_v2_realtime"]
    assert query["audio_format"] == ["pcm_16000"]
    assert query["commit_strategy"] == ["vad"]
