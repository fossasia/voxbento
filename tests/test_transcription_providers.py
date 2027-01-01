from __future__ import annotations

import asyncio
import gc
import json
import logging
import queue
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse, urlsplit

import httpx
import numpy as np
import pytest
import websockets
from tenacity import RetryError, wait_none

import portal.globals as pg
from portal.live_demo import AudioPipe
from portal.transcription import aggregator as aggregator_module
from portal.transcription.aggregator import CaptionAggregator
from portal.transcription.providers import elevenlabs, openai
from portal.transcription.providers import local as local_provider
from portal.transcription.providers.base import ProviderConfig, TranscriptionProvider, pcm_to_wav
from portal.transcription.providers.local import LocalProvider
from portal.transcription.providers.nvidia import NVIDIAProvider
from portal.transcription.vocabulary import SpeechVocabulary
from portal.websockets.manager import broadcast_transcription, listener_manager


def _atlas_response(status: int, body: object) -> httpx.Response:
    return httpx.Response(
        status,
        json=body,
        request=httpx.Request("GET", "https://api.atlascloud.ai/api/v1/model/prediction/p"),
    )


def _completed_payload(text: str) -> dict:
    return {
        "code": 200,
        "data": {"id": "p", "status": "completed", "outputs": [text], "stt_result": {"text": text}},
    }


def _atlas_client(submit: httpx.Response, polls: list) -> MagicMock:
    client = MagicMock()
    client.post = AsyncMock(return_value=submit)
    client.get = AsyncMock(side_effect=polls)
    return client


async def _run_atlas(provider, client: MagicMock, language: str = "en-US") -> str:
    with (
        patch("portal.transcription.providers.atlascloud.get_http_client", return_value=client),
        patch("portal.transcription.providers.atlascloud.asyncio.sleep", new_callable=AsyncMock),
    ):
        return await provider.process_chunk(
            b"\x00" * 3200, language, "bytedance/seed-asr-2.0", ProviderConfig(api_key="fake")
        )


@pytest.mark.anyio
class TestTranscriptionProviders:
    async def test_atlascloud_process_chunk_submits_once_and_polls(self):
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 200, "data": {"id": "prediction-1", "status": "processing"}}),
            polls=[_atlas_response(200, _completed_payload("Hello from Atlas"))],
        )

        result = await _run_atlas(AtlasCloudProvider(), mock_client)

        assert result == "Hello from Atlas"
        mock_client.post.assert_awaited_once()
        mock_client.get.assert_awaited_once()
        payload = mock_client.post.await_args.kwargs["json"]
        assert payload["model"] == "bytedance/seed-asr-2.0"
        assert payload["audio_url"].startswith("data:audio/wav;base64,")
        assert payload["format"] == "wav"
        assert payload["language"] == "en-US"

    async def test_atlascloud_reads_the_stt_result_shape_the_api_returns(self):
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        # Shape of a real seed-asr-2.0 prediction: stt_result carries the text, outputs repeats it.
        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 200, "data": {"id": "p", "status": "processing", "outputs": None}}),
            polls=[
                _atlas_response(
                    200,
                    {
                        "code": 200,
                        "data": {
                            "id": "p",
                            "status": "completed",
                            "outputs": ["Hello. This is a test of."],
                            "stt_result": {"text": " Hello. This is a test of. ", "duration": 1.5, "words": []},
                        },
                    },
                )
            ],
        )

        assert await _run_atlas(AtlasCloudProvider(), mock_client) == "Hello. This is a test of."

    async def test_atlascloud_completed_without_speech_returns_empty(self):
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(200, _completed_payload("")),
            polls=[],
        )

        assert await _run_atlas(AtlasCloudProvider(), mock_client) == ""
        mock_client.get.assert_not_awaited()

    async def test_atlascloud_outputs_only_empty_speech_returns_empty(self):
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 200, "data": {"id": "p", "status": "completed", "outputs": [""]}}),
            polls=[],
        )

        assert await _run_atlas(AtlasCloudProvider(), mock_client) == ""
        mock_client.get.assert_not_awaited()

    async def test_atlascloud_exhausted_transient_poll_failures_raise_provider_error(self):
        from portal.transcription.providers.atlascloud import AtlasCloudError, AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 200, "data": {"id": "p", "status": "processing"}}),
            polls=[_atlas_response(503, {"code": 503, "msg": "unavailable"})] * 2,
        )

        with patch("portal.transcription.providers.atlascloud.MAX_POLL_ATTEMPTS", 2):
            with pytest.raises(AtlasCloudError, match="after 2 attempts"):
                await _run_atlas(AtlasCloudProvider(), mock_client)
        assert mock_client.get.await_count == 2

    async def test_atlascloud_omits_language_in_auto_detect(self):
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        mock_client = _atlas_client(submit=_atlas_response(200, _completed_payload("hi")), polls=[])

        await _run_atlas(AtlasCloudProvider(), mock_client, language="")

        assert "language" not in mock_client.post.await_args.kwargs["json"]

    @pytest.mark.parametrize("status", [401, 403])
    async def test_atlascloud_auth_failure_raises_with_the_provider_message(self, status):
        from portal.transcription.providers.atlascloud import AtlasCloudError, AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(status, {"code": status, "msg": "Invalid key", "data": None}),
            polls=[],
        )

        with pytest.raises(AtlasCloudError, match=rf"HTTP {status}: Invalid key"):
            await _run_atlas(AtlasCloudProvider(), mock_client)
        mock_client.get.assert_not_awaited()

    async def test_atlascloud_api_level_error_body_keeps_its_message(self):
        from portal.transcription.providers.atlascloud import AtlasCloudError, AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 401, "msg": "Invalid key", "data": None}),
            polls=[],
        )

        with pytest.raises(AtlasCloudError, match="Invalid key"):
            await _run_atlas(AtlasCloudProvider(), mock_client)

    async def test_atlascloud_failed_prediction_raises_instead_of_returning_empty(self):
        from portal.transcription.providers.atlascloud import AtlasCloudError, AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 200, "data": {"id": "p", "status": "processing"}}),
            polls=[_atlas_response(200, {"code": 200, "data": {"id": "p", "status": "failed", "error": "bad audio"}})],
        )

        with pytest.raises(AtlasCloudError, match="bad audio"):
            await _run_atlas(AtlasCloudProvider(), mock_client)

    @pytest.mark.parametrize(
        "submit_body",
        [
            ["not", "an", "object"],
            {"code": 200, "data": "not-an-object"},
            {"code": 200, "data": {"status": "processing"}},
        ],
    )
    async def test_atlascloud_malformed_submit_payload_raises(self, submit_body):
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        mock_client = _atlas_client(submit=_atlas_response(200, submit_body), polls=[])

        with pytest.raises(ValueError):
            await _run_atlas(AtlasCloudProvider(), mock_client)

    async def test_atlascloud_retries_transient_poll_failures(self):
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 200, "data": {"id": "p", "status": "processing"}}),
            polls=[
                _atlas_response(429, {"code": 429, "msg": "slow down"}),
                _atlas_response(503, {"code": 503, "msg": "unavailable"}),
                httpx.ConnectError("boom", request=httpx.Request("GET", "https://api.atlascloud.ai/x")),
                _atlas_response(200, _completed_payload("recovered")),
            ],
        )

        assert await _run_atlas(AtlasCloudProvider(), mock_client) == "recovered"
        assert mock_client.get.await_count == 4
        mock_client.post.assert_awaited_once()

    async def test_atlascloud_does_not_retry_an_auth_failure_while_polling(self):
        from portal.transcription.providers.atlascloud import AtlasCloudError, AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 200, "data": {"id": "p", "status": "processing"}}),
            polls=[_atlas_response(401, {"code": 401, "msg": "Invalid key"})],
        )

        with pytest.raises(AtlasCloudError, match="HTTP 401: Invalid key"):
            await _run_atlas(AtlasCloudProvider(), mock_client)
        assert mock_client.get.await_count == 1

    async def test_atlascloud_poll_budget_is_short_enough_for_live_audio(self):
        from portal.transcription.providers import atlascloud

        assert atlascloud.MAX_POLL_ATTEMPTS * atlascloud.POLL_INTERVAL_SECONDS <= 12
        assert atlascloud.TRANSCRIBE_DEADLINE_SECONDS <= 12

    async def test_atlascloud_times_out_when_the_prediction_never_finishes(self):
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        still_running = _atlas_response(200, {"code": 200, "data": {"id": "p", "status": "processing"}})
        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 200, "data": {"id": "p", "status": "processing"}}),
            polls=[still_running] * 3,
        )

        with patch("portal.transcription.providers.atlascloud.MAX_POLL_ATTEMPTS", 3):
            with pytest.raises(TimeoutError):
                await _run_atlas(AtlasCloudProvider(), mock_client)
        assert mock_client.get.await_count == 3

    @pytest.mark.parametrize(
        "prediction",
        [
            {"id": "p", "status": "completed"},
            {"id": "p", "status": "completed", "stt_result": {"text": 123}, "outputs": None},
            {"id": "p", "status": "completed", "stt_result": {}, "outputs": []},
            {"id": "p", "status": "completed", "outputs": [None]},
        ],
    )
    async def test_atlascloud_malformed_completed_result_raises_on_submit_path(self, prediction):
        from portal.transcription.providers.atlascloud import AtlasCloudError, AtlasCloudProvider

        mock_client = _atlas_client(submit=_atlas_response(200, {"code": 200, "data": prediction}), polls=[])

        with pytest.raises(AtlasCloudError, match="no valid transcript"):
            await _run_atlas(AtlasCloudProvider(), mock_client)

    @pytest.mark.parametrize(
        "prediction",
        [
            {"id": "p", "status": "completed"},
            {"id": "p", "status": "completed", "stt_result": {"text": 123}, "outputs": None},
        ],
    )
    async def test_atlascloud_malformed_completed_result_raises_on_poll_path(self, prediction):
        from portal.transcription.providers.atlascloud import AtlasCloudError, AtlasCloudProvider

        mock_client = _atlas_client(
            submit=_atlas_response(200, {"code": 200, "data": {"id": "p", "status": "processing"}}),
            polls=[_atlas_response(200, {"code": 200, "data": prediction})],
        )

        with pytest.raises(AtlasCloudError, match="no valid transcript"):
            await _run_atlas(AtlasCloudProvider(), mock_client)

    async def test_atlascloud_deadline_covers_slow_http_responses(self):
        import time

        from portal.transcription.providers import atlascloud
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        processing = _atlas_response(200, {"code": 200, "data": {"id": "p", "status": "processing"}})

        async def slow_get(*args, **kwargs):
            await asyncio.sleep(0.2)
            return processing

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=processing)
        mock_client.get = AsyncMock(side_effect=slow_get)

        # Real sleeps: each poll takes ~0.2s of HTTP time plus the poll interval, 12 attempts would take
        # several seconds; the elapsed-time deadline must cut it off first.
        with (
            patch("portal.transcription.providers.atlascloud.get_http_client", return_value=mock_client),
            patch.object(atlascloud, "TRANSCRIBE_DEADLINE_SECONDS", 0.5),
            patch.object(atlascloud, "POLL_INTERVAL_SECONDS", 0.1),
        ):
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                await AtlasCloudProvider().process_chunk(
                    b"\x00" * 3200, "en-US", "bytedance/seed-asr-2.0", ProviderConfig(api_key="fake")
                )
            elapsed = time.monotonic() - started

        assert elapsed < 1.5
        assert mock_client.post.await_count == 1

    async def test_atlascloud_deadline_covers_a_slow_submission(self):
        import time

        from portal.transcription.providers import atlascloud
        from portal.transcription.providers.atlascloud import AtlasCloudProvider

        async def slow_post(*args, **kwargs):
            await asyncio.sleep(5)

        mock_client = MagicMock()
        mock_client.post = AsyncMock(side_effect=slow_post)

        with (
            patch("portal.transcription.providers.atlascloud.get_http_client", return_value=mock_client),
            patch.object(atlascloud, "TRANSCRIBE_DEADLINE_SECONDS", 0.3),
        ):
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                await AtlasCloudProvider().process_chunk(
                    b"\x00" * 3200, "en-US", "bytedance/seed-asr-2.0", ProviderConfig(api_key="fake")
                )

        assert time.monotonic() - started < 1.5

    async def test_atlascloud_missing_key_raises_without_a_request(self):
        from portal.transcription.providers.atlascloud import AtlasCloudError, AtlasCloudProvider

        provider = AtlasCloudProvider()
        with patch("portal.transcription.providers.atlascloud.get_http_client") as mock_get_client:
            with pytest.raises(AtlasCloudError, match="API key missing"):
                await provider.process_chunk(
                    b"\x00" * 100,
                    "en-US",
                    "bytedance/seed-asr-2.0",
                    ProviderConfig(api_key=None),
                )

        mock_get_client.assert_not_called()

    async def test_pcm_to_wav_produces_valid_wav_header(self):
        result = pcm_to_wav(b"\x00" * 3200, sample_rate=16000)
        assert result.startswith(b"RIFF")
        assert len(result) > 3200

    async def test_provider_config_get_key_returns_api_key(self):
        config = ProviderConfig(api_key="test-key-abc")
        assert config.get_key() == "test-key-abc"

    async def test_provider_config_get_key_returns_none(self):
        config = ProviderConfig(api_key=None)
        assert config.get_key() is None

    async def test_openai_process_chunk_returns_empty_on_missing_key(self):
        from portal.transcription.providers.openai import OpenAIProvider

        provider = OpenAIProvider()
        config = ProviderConfig(api_key=None)
        result = await provider.process_chunk(b"\x00" * 100, "en", "whisper-1", config)
        assert result == ""

    async def test_openai_process_chunk_calls_api_with_wav(self):
        from portal.transcription.providers.openai import OpenAIProvider

        provider = OpenAIProvider()
        config = ProviderConfig(api_key="fake")

        mock_client = MagicMock()
        mock_client.is_closed = False
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"text": "Hello"}
        mock_client.post = AsyncMock(return_value=mock_response)

        pg.shared_http_client = mock_client

        try:
            result = await provider.process_chunk(b"\x00" * 3200, "en", "whisper-1", config)
            assert result == "Hello"

            mock_client.post.assert_called_once()
            call_args = mock_client.post.call_args
            parsed_url = urlparse(call_args[0][0])
            assert parsed_url.hostname == "api.openai.com"
        finally:
            pg.shared_http_client = None

    async def test_openai_process_chunk_wav_header_matches_ffmpeg_rate(self):
        import io
        import wave

        from portal.transcription.providers.openai import OpenAIProvider

        provider = OpenAIProvider()
        config = ProviderConfig(api_key="fake")

        mock_client = MagicMock()
        mock_client.is_closed = False
        mock_response = MagicMock()
        mock_response.json.return_value = {"text": "Hello"}
        mock_client.post = AsyncMock(return_value=mock_response)

        pg.shared_http_client = mock_client

        try:
            await provider.process_chunk(b"\x00" * 3200, "en", "whisper-1", config)
            wav_data = mock_client.post.call_args.kwargs["files"]["file"][1]
            with wave.open(io.BytesIO(wav_data)) as wf:
                # The worker runs ffmpeg at 24 kHz for OpenAI booths
                assert wf.getframerate() == 24000
        finally:
            pg.shared_http_client = None

    async def test_openai_run_stream_reads_three_seconds_at_provider_rate(self):
        from portal.transcription.providers.openai import OpenAIProvider

        provider = OpenAIProvider()
        provider.process_chunk = AsyncMock(return_value="")
        read_sizes = []

        async def readexactly(size):
            read_sizes.append(size)
            if len(read_sizes) == 1:
                return bytes(size)
            raise asyncio.IncompleteReadError(b"", size)

        process = MagicMock()
        process.returncode = None
        process.stdout.readexactly = readexactly

        await provider.run_stream(
            process,
            "en",
            "whisper-1",
            ProviderConfig(api_key="fake"),
            AsyncMock(),
            "booth-1",
        )

        # 3 seconds of 16-bit mono audio at OpenAI's 24 kHz
        assert read_sizes[0] == 24000 * 2 * 3 == 144000

    async def test_openai_process_chunk_retries_connection_error_then_raises(self) -> None:
        provider = openai.OpenAIProvider()
        config = ProviderConfig(api_key="fake")
        error = httpx.ConnectError("Connection error")
        mock_client = MagicMock()
        mock_client.post = AsyncMock(side_effect=error)

        with (
            patch.object(openai, "get_http_client", return_value=mock_client),
            patch.object(openai, "wait_exponential", return_value=wait_none()),
            pytest.raises(RetryError) as exc,
        ):
            await provider.process_chunk(b"\x00" * 3200, "en", "whisper-1", config)

        assert mock_client.post.await_count == 3
        assert exc.value.last_attempt.exception() is error

    async def test_openai_process_chunk_raises_on_auth_error_without_retry(self):
        from portal.transcription.providers.openai import OpenAIProvider

        provider = OpenAIProvider()
        config = ProviderConfig(api_key="fake")

        mock_client = MagicMock()
        mock_client.is_closed = False
        mock_response = MagicMock()
        mock_response.status_code = 401
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "unauthorized",
            request=httpx.Request("POST", "https://api.openai.com"),
            response=httpx.Response(401),
        )
        mock_client.post = AsyncMock(return_value=mock_response)

        pg.shared_http_client = mock_client
        try:
            # A 401 must surface (not return an empty transcript) and must not be retried.
            with pytest.raises(httpx.HTTPStatusError):
                await provider.process_chunk(b"\x00" * 3200, "en", "whisper-1", config)
            mock_client.post.assert_called_once()
        finally:
            pg.shared_http_client = None

    async def test_local_model_ref_counting(self):
        from portal.transcription.providers.local import (
            _active_booths_per_model,
            decrement_model_ref,
            increment_model_ref,
        )

        # Ensure clean state for this test
        _active_booths_per_model["tiny"] = 0

        increment_model_ref("tiny")
        increment_model_ref("tiny")
        assert _active_booths_per_model["tiny"] == 2

        decrement_model_ref("tiny")
        assert _active_booths_per_model["tiny"] == 1

        decrement_model_ref("tiny")
        assert _active_booths_per_model["tiny"] == 0

        decrement_model_ref("tiny")
        assert _active_booths_per_model["tiny"] == 0

    async def test_local_model_ref_decrement_never_goes_negative(self):
        from portal.transcription.providers.local import _active_booths_per_model, decrement_model_ref

        decrement_model_ref("nonexistent-model")
        assert _active_booths_per_model.get("nonexistent-model", 0) == 0

    async def test_transcription_eviction_loop_does_not_block_on_model_load(self):
        import threading
        import time

        from portal.transcription.providers.local import _loaded_models, eviction_loop

        model_size = "test-model-slow-load"
        if model_size in _loaded_models:
            del _loaded_models[model_size]

        lock_acquired_event = threading.Event()
        release_lock_event = threading.Event()

        def simulated_slow_load(*args, **kwargs):
            lock_acquired_event.set()
            release_lock_event.wait(timeout=5.0)
            return MagicMock()

        def background_loader():
            with patch("faster_whisper.WhisperModel", side_effect=simulated_slow_load):
                from portal.transcription.providers.local import get_model

                get_model(model_size)

        t = threading.Thread(target=background_loader)
        t.start()

        while not lock_acquired_event.is_set():
            await asyncio.sleep(0.01)

        start_time = time.time()

        with patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError()]):
            try:
                await asyncio.wait_for(eviction_loop(), timeout=1.0)
            except asyncio.CancelledError:
                pass
            except TimeoutError:
                pytest.fail("Eviction loop timed out because it was blocked by the model loading lock!")

        elapsed = time.time() - start_time
        assert elapsed < 1.0, f"Eviction loop blocked for {elapsed} seconds, indicating lock contention!"

        release_lock_event.set()
        t.join()

    async def test_local_provider_applies_hallucination_filters(self):
        import numpy as np

        from portal.transcription.providers.local import LocalProvider

        provider = LocalProvider()

        with patch("portal.transcription.providers.local.get_model") as mock_get_model:
            # Create a dummy function with the expected signature so inspect.signature works
            def dummy_transcribe(
                audio,
                beam_size=5,
                vad_filter=False,
                language=None,
                word_timestamps=False,
                compression_ratio_threshold=2.4,
                no_speech_threshold=0.6,
                log_prob_threshold=-1.0,
                condition_on_previous_text=False,
                **kwargs,
            ):
                pass

            mock_model = MagicMock()
            mock_model.transcribe = MagicMock(spec=dummy_transcribe)
            mock_get_model.return_value = mock_model

            # Mock a segment with valid speech
            mock_segment = MagicMock()
            mock_segment.text = "Hello world"

            mock_word1 = MagicMock()
            mock_word1.word = "Hello"
            mock_word1.end = 1.5

            mock_word2 = MagicMock()
            mock_word2.word = " world"
            mock_word2.end = 2.0

            mock_segment.words = [mock_word1, mock_word2]

            # Transcribe returns an iterable of segments and info
            mock_model.transcribe.return_value = ([mock_segment], None)

            # Run inference with dummy audio
            audio_data = np.zeros(16000, dtype=np.float32)
            result = provider._run_inference(audio_data, "en", "tiny", None)

            # Verify that valid speech passes through
            assert result == "Hello world"

            # Verify that the anti-hallucination filters are strictly applied
            mock_model.transcribe.assert_called_once()
            _, kwargs = mock_model.transcribe.call_args

            assert kwargs.get("compression_ratio_threshold") == 2.4
            assert kwargs.get("no_speech_threshold") == 0.6
            assert kwargs.get("log_prob_threshold") == -1.0
            assert kwargs.get("condition_on_previous_text") is False
            assert kwargs.get("vad_filter") is True


class _Word:
    def __init__(self, word: str, end: float) -> None:
        self.word, self.end = word, end


class _Segment:
    def __init__(self, *words: _Word) -> None:
        self.words = list(words)
        self.text = "".join(w.word for w in words)


@pytest.mark.anyio
async def test_local_whisper_drops_only_the_overlap_it_actually_heard_again():
    """Words in the overlap are dropped by its real length: none for a first chunk, and a
    chunk shorter than a second does not shorten the next overlap."""
    from portal.transcription.providers.base import BoothTranscriptionState
    from portal.transcription.providers.local import OVERLAP_BYTES, LocalProvider

    heard: list[float] = []
    words = [_Segment(_Word("early", 0.5), _Word(" late", 1.5))]

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            heard.append(len(audio) / 16000)
            return words, None

    provider = LocalProvider()
    state = BoothTranscriptionState(booth_id="b")
    config = ProviderConfig(api_key=None)
    with patch("portal.transcription.providers.local.get_model", return_value=FakeModel()):
        # The first chunk has no overlap: a word ending at 0.5 s is new speech.
        assert await provider.process_chunk(b"\0" * 64000, "en", "tiny", config, state) == "early late"
        assert len(state.overlap_buffer) == OVERLAP_BYTES
        # A 0.4 s chunk is heard after the full 1 s overlap, and the next overlap is still 1 s.
        assert await provider.process_chunk(b"\0" * 12800, "en", "tiny", config, state) == "late"
        assert heard[-1] == pytest.approx(1.4)
        assert len(state.overlap_buffer) == OVERLAP_BYTES
        # Without session state there is no overlap at all.
        assert await provider.process_chunk(b"\0" * 64000, "en", "tiny", config) == "early late"


@pytest.mark.anyio
async def test_local_whisper_takes_its_prompt_from_the_config():
    from portal.transcription.providers.local import LocalProvider

    prompts: list[str | None] = []

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            prompts.append(kwargs.get("initial_prompt"))
            return [], None

    with patch("portal.transcription.providers.local.get_model", return_value=FakeModel()):
        await LocalProvider().process_chunk(b"\0" * 3200, "en", "tiny", ProviderConfig(None, prompt="Glossary: X."))
        await LocalProvider().process_chunk(b"\0" * 3200, "en", "tiny", ProviderConfig(None))
    assert prompts == ["Glossary: X.", None]


@pytest.mark.anyio
@pytest.mark.parametrize(("returncode", "full_chunks"), [(None, 2), (0, 3)])
async def test_chunks_still_queued_when_the_audio_ends_are_transcribed(returncode, full_chunks):
    """The pipe can still hold full chunks and a short tail after ffmpeg exits."""

    class SlowProvider(TranscriptionProvider):
        async def process_chunk(self, chunk, language_code, model_variant, config, booth_state=None):
            await asyncio.sleep(0)  # let the reader finish while inference is still running
            return f"words {len(chunk)}"

    captions = []

    async def broadcast(booth_id, message):
        captions.append(message)

    three_seconds = 16000 * 2 * 3
    process = SimpleNamespace(stdout=asyncio.StreamReader(), returncode=returncode)
    process.stdout.feed_data(bytes(three_seconds * full_chunks + 1000))
    process.stdout.feed_eof()
    await SlowProvider().run_stream(process, "en", "m", ProviderConfig(None), broadcast, "b")
    assert _finals(captions) == ["words 96000 " * full_chunks + "words 1000"]
    assert captions[-1]["segment_id"] == captions[-2]["segment_id"]
    assert captions[-1]["seq"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "The doors will open soon. Please wait",
            [("final", "The doors will open soon."), ("partial", "Please wait"), ("final", "Please wait")],
        ),
        ("The doors will open soon.", [("final", "The doors will open soon."), ("clear", "")]),
        ("", [("clear", "")]),
    ],
)
async def test_chunked_eof_only_finalizes_pending_words(text, expected):
    pipe = AudioPipe()
    pipe.write(bytes(1000))
    pipe.close()
    provider = openai.OpenAIProvider()
    provider.process_chunk = AsyncMock(return_value=text)
    captions = []

    async def broadcast(booth_id, message):
        captions.append((message["status"], message["text"]))

    await provider.run_stream(pipe, "en", "whisper-1", ProviderConfig("fake"), broadcast, "b")
    assert captions == expected


@pytest.mark.anyio
async def test_chunked_eof_ends_the_overload_pause_and_drains_the_short_tail():
    pipe = AudioPipe()
    # Six full chunks trigger four drops. The final short chunk waits for queue space.
    pipe.write(bytes(16000 * 2 * 3 * 6 + 1000))
    pipe.close()
    provider = TranscriptionProvider()
    provider.process_chunk = AsyncMock(return_value="last words")
    broadcast = AsyncMock()
    await asyncio.wait_for(provider.run_stream(pipe, "en", "m", ProviderConfig(None), broadcast, "b"), 1)
    notice, *captions = [call.args[1] for call in broadcast.await_args_list]
    assert "overloaded" in notice
    assert _finals(captions) == ["last words"]
    provider.process_chunk.assert_awaited_once()
    assert len(provider.process_chunk.await_args.args[0]) == 1000


@pytest.mark.anyio
@pytest.mark.parametrize(("returncode", "full_chunks"), [(None, 2), (0, 3)])
async def test_chunked_eof_wakes_paused_inference_when_the_queue_refills(returncode, full_chunks):
    chunk_size = 16000 * 2 * 3
    process = SimpleNamespace(stdout=asyncio.StreamReader(), returncode=None)
    process.stdout.feed_data(bytes(6 * chunk_size))
    provider = TranscriptionProvider()
    provider.process_chunk = AsyncMock(side_effect=("we", "are", "ready", "now"))
    captions = []

    async def broadcast(booth_id, message):
        if isinstance(message, str):
            assert "overloaded" in message
            # The reader runs next, once inference has begun its overload pause.
            process.returncode = returncode
            process.stdout.feed_data(bytes(full_chunks * chunk_size + 1000))
            process.stdout.feed_eof()
        else:
            captions.append(message)

    await asyncio.wait_for(provider.run_stream(process, "en", "m", ProviderConfig(None), broadcast, "b"), 1)
    assert [len(call.args[0]) for call in provider.process_chunk.await_args_list] == [chunk_size] * full_chunks + [1000]
    assert _finals(captions) == ["we are ready" if full_chunks == 2 else "we are ready now"]


@pytest.mark.anyio
async def test_cancelling_chunked_stream_stops_reader_and_inference_without_finalizing():
    started = asyncio.Event()
    delayed = asyncio.get_running_loop().create_future()

    class SlowProvider(TranscriptionProvider):
        async def process_chunk(self, chunk, language_code, model_variant, config, booth_state=None):
            if not chunk[0]:
                return "Please wait"
            started.set()
            return await delayed

    pipe = AudioPipe()
    chunk_size = 16000 * 2 * 3
    pipe.write(bytes(chunk_size) + b"\x01" * chunk_size)
    broadcast = AsyncMock()
    before = asyncio.all_tasks()
    task = asyncio.create_task(SlowProvider().run_stream(pipe, "en", "m", ProviderConfig(None), broadcast, "b"))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert delayed.cancelled()
    assert not (asyncio.all_tasks() - before)
    broadcast.assert_awaited_once()
    assert broadcast.await_args.args[1]["status"] == "partial"


def _riva(received: bytearray, results: list[tuple[str, bool]]):
    """nvidia-riva-client's surface: ``ASRService`` has offline_recognize and streaming_response_generator."""

    class ASRService:
        def __init__(self, auth):
            pass

        def offline_recognize(self, audio, config):
            raise AssertionError("streaming is expected")

        def streaming_response_generator(self, audio_chunks, streaming_config):
            for chunk in audio_chunks:
                received.extend(chunk)
            for transcript, is_final in results:
                alternative = SimpleNamespace(transcript=transcript)
                yield SimpleNamespace(results=[SimpleNamespace(alternatives=[alternative], is_final=is_final)])

    def anything(*args, **kwargs):
        return SimpleNamespace()

    return SimpleNamespace(
        Auth=anything,
        ASRService=ASRService,
        RecognitionConfig=anything,
        StreamingRecognitionConfig=anything,
        AudioEncoding=SimpleNamespace(LINEAR_PCM=1),
    )


async def _run_nvidia(
    monkeypatch, results: list[tuple[str, bool]], *, slow: bool = False, fail: bool = False
) -> tuple[bytearray, list]:
    received = bytearray()
    client = _riva(received, results)
    monkeypatch.setitem(sys.modules, "riva", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "riva.client", client)
    monkeypatch.setattr("portal.config.settings.nvidia_function_id", "fn")
    pipe = AudioPipe()
    pipe.write(b"\x10\x27" * 16000)
    pipe.close()
    captions = []

    async def broadcast(booth_id, message):
        if slow and message.get("status") == "final":
            await asyncio.sleep(0.02)  # a final takes a while to publish (database, delivery)
        if fail and message.get("status") == "final":
            raise RuntimeError("delivery failed")
        captions.append(message)

    await asyncio.wait_for(
        NVIDIAProvider().run_stream(pipe, "en", "parakeet", ProviderConfig(api_key="nvapi-x"), broadcast, "b", None), 5
    )
    return received, captions


def _finals(captions: list) -> list[str]:
    return [c["text"] for c in captions if c.get("status") == "final"]


@pytest.mark.anyio
async def test_nvidia_streams_audio_through_the_method_the_riva_client_has(monkeypatch):
    received, captions = await _run_nvidia(monkeypatch, [("Good morning", False), ("Good morning everyone.", True)])
    assert len(received) == 32000, "the audio reached Riva"
    assert _finals(captions) == ["Good morning everyone."]


@pytest.mark.anyio
@pytest.mark.parametrize("read_error", [False, True])
@pytest.mark.parametrize("reader_exited", [False, True])
async def test_nvidia_end_of_input_with_a_full_queue(monkeypatch, read_error, reader_exited):
    """Only the event loop can release the delayed reader. An exited reader never frees a slot."""
    loop = asyncio.get_running_loop()
    loop_thread = threading.current_thread()
    release = threading.Event()

    class CheckedQueue(queue.Queue):
        def put(self, item, block=True, timeout=None):
            # Fail safely even if a regression would prevent asyncio's own timeout from firing.
            if block and self.full() and threading.current_thread() is loop_thread:
                pytest.fail("blocking the event loop on a full audio queue")
            return super().put(item, block, timeout)

    monkeypatch.setattr(queue, "Queue", CheckedQueue)
    received = bytearray()
    client = _riva(received, [("Last words.", True)])
    respond = client.ASRService.streaming_response_generator

    def streaming_response_generator(self, audio_chunks, streaming_config):
        if not reader_exited and release.wait(5):
            yield from respond(self, audio_chunks, streaming_config)

    monkeypatch.setattr(client.ASRService, "streaming_response_generator", streaming_response_generator)
    monkeypatch.setitem(sys.modules, "riva", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "riva.client", client)
    monkeypatch.setattr("portal.config.settings.nvidia_function_id", "fn")
    pipe = AudioPipe()
    audio = b"".join(bytes([i]) * 4096 for i in range(100))
    pipe.write(audio)
    pipe.close()
    read = pipe.stdout.read

    async def read_to_end(size):
        chunk = await read(size)
        if not chunk:
            loop.call_soon(release.set)
            if read_error:
                raise OSError("audio pipe closed")
        return chunk

    monkeypatch.setattr(pipe.stdout, "read", read_to_end)
    captions = []

    async def broadcast(booth_id, message):
        captions.append(message)

    try:
        await asyncio.wait_for(
            NVIDIAProvider().run_stream(pipe, "en", "parakeet", ProviderConfig(api_key="nvapi-x"), broadcast, "b"), 5
        )
    finally:
        release.set()
    assert received == (b"" if reader_exited else audio)
    assert _finals(captions) == ([] if reader_exited else ["Last words."])


@pytest.mark.anyio
async def test_an_empty_nvidia_final_ends_the_segment(monkeypatch):
    """After a cut, an empty final must reset the count, or the next segment's words are taken as already sent."""
    words = " ".join(f"w{i}" for i in range(50))
    results = [(words, False), ("", False), ("", True), ("next words", False), ("next words.", True)]
    _, captions = await _run_nvidia(monkeypatch, results)
    assert _finals(captions) == [words, "next words."]


@pytest.mark.anyio
async def test_a_result_from_a_replaced_nvidia_stream_is_not_published(monkeypatch):
    """A stalled stream's thread can still send a result after its stream was replaced; it must not come out late."""
    client = _riva(bytearray(), [])
    streams = []
    replaced = threading.Event()

    class Stalled:
        """A result the thread is still reading when its stream is replaced: past the stop check, not handed over."""

        is_final = True

        @property
        def alternatives(self):
            replaced.wait(5)
            return [SimpleNamespace(transcript="late.")]

    def streaming_response_generator(self, audio_chunks, streaming_config):
        streams.append(self)
        if len(streams) == 1:
            # Reads no audio, so the queue fills and the stream is replaced.
            yield SimpleNamespace(results=[Stalled()])
            return
        replaced.set()
        for _ in audio_chunks:
            pass
        alternative = SimpleNamespace(transcript="second.")
        yield SimpleNamespace(results=[SimpleNamespace(alternatives=[alternative], is_final=True)])

    monkeypatch.setattr(client.ASRService, "streaming_response_generator", streaming_response_generator)
    monkeypatch.setitem(sys.modules, "riva", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "riva.client", client)
    monkeypatch.setattr("portal.config.settings.nvidia_function_id", "fn")
    captions = []

    async def broadcast(booth_id, message):
        captions.append(message)

    pipe = AudioPipe()
    pipe.write(b"\0" * 4096 * 110)
    pipe.close()
    await asyncio.wait_for(
        NVIDIAProvider().run_stream(pipe, "en", "parakeet", ProviderConfig(api_key="nvapi-x"), broadcast, "b", None), 5
    )
    await asyncio.sleep(0.1)  # time for a late result to come out, if it could
    assert len(streams) == 2
    assert _finals(captions) == ["second."]


@pytest.mark.anyio
@pytest.mark.parametrize("eof", [False, True])
async def test_stopping_nvidia_before_a_queued_caption_starts(monkeypatch, eof):
    """Stop has been requested when the recognition thread hands a caption to the loop."""
    client = _riva(bytearray(), [])
    submit = asyncio.run_coroutine_threadsafe
    finished = asyncio.Event()

    def streaming_response_generator(self, audio_chunks, streaming_config):
        alternative = SimpleNamespace(transcript="Too late.")
        yield SimpleNamespace(results=[SimpleNamespace(alternatives=[alternative], is_final=True)])

    def stop_before_submit(coro, loop):
        async def deliver():
            try:
                await coro
            finally:
                finished.set()

        loop.call_soon_threadsafe(run.cancel)
        return submit(deliver(), loop)

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", stop_before_submit)
    monkeypatch.setattr(client.ASRService, "streaming_response_generator", streaming_response_generator)
    monkeypatch.setitem(sys.modules, "riva", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "riva.client", client)
    monkeypatch.setattr("portal.config.settings.nvidia_function_id", "fn")
    pipe = AudioPipe()
    pipe.write(b"\0" * 4096)
    if eof:
        pipe.close()
    broadcast = AsyncMock()

    async def supervise():
        with pytest.raises(asyncio.CancelledError):
            await NVIDIAProvider().run_stream(pipe, "en", "parakeet", ProviderConfig(api_key="nvapi-x"), broadcast, "b")
        # A caller such as asyncio.timeout can clear cancellation and keep running.
        asyncio.current_task().uncancel()
        await asyncio.wait_for(finished.wait(), 2)

    run = asyncio.create_task(supervise())
    await asyncio.wait_for(run, 2)
    broadcast.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("resume_at", [None, "stop", "stop_during_drain"])
async def test_stopping_nvidia_does_not_wait_for_a_stalled_listener(monkeypatch, resume_at):
    """A caption stuck on a listener that stopped reading must not hold the booth's stop up."""
    client = _riva(bytearray(), [])
    reader_stopped = threading.Event()

    def streaming_response_generator(self, audio_chunks, streaming_config):
        alternative = SimpleNamespace(transcript="first.")
        yield SimpleNamespace(results=[SimpleNamespace(alternatives=[alternative], is_final=True)])
        for _ in audio_chunks:
            pass
        reader_stopped.set()

    monkeypatch.setattr(client.ASRService, "streaming_response_generator", streaming_response_generator)
    monkeypatch.setitem(sys.modules, "riva", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "riva.client", client)
    monkeypatch.setattr("portal.config.settings.nvidia_function_id", "fn")
    sending = asyncio.Event()
    stopped = asyncio.Event()
    resume = asyncio.Event()
    delivered = []

    async def broadcast(booth_id, message):
        sending.set()
        try:
            await resume.wait()
            delivered.append(message)
        finally:
            stopped.set()

    pipe = AudioPipe()
    pipe.write(b"\0" * 4096 * 20)
    run = asyncio.create_task(
        NVIDIAProvider().run_stream(pipe, "en", "parakeet", ProviderConfig(api_key="nvapi-x"), broadcast, "b", None)
    )
    try:
        await asyncio.wait_for(sending.wait(), 5)
        if resume_at == "stop_during_drain":
            draining = asyncio.Event()
            wrap_future = asyncio.wrap_future

            def watch_drain(future, *, loop=None):
                if asyncio.current_task() is run:
                    draining.set()
                return wrap_future(future, loop=loop)

            # Cancel after EOF, once the worker starts waiting for the pending caption.
            monkeypatch.setattr(asyncio, "wrap_future", watch_drain)
            pipe.close()
            await asyncio.wait_for(draining.wait(), 2)
        run.cancel()
        if resume_at is not None:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 2)
        await asyncio.wait_for(stopped.wait(), 2)
        assert await asyncio.to_thread(reader_stopped.wait, 2)
        assert not delivered
    finally:
        pipe.close()


@pytest.mark.anyio
@pytest.mark.parametrize("slow", [False, True])
async def test_a_long_nvidia_utterance_is_split_once_not_repeated(monkeypatch, slow):
    """Riva's interim text is the whole utterance so far; each word is published once."""
    words = [f"w{i}" for i in range(120)]
    interims = [(" ".join(words[:count]), False) for count in range(5, 121, 5)]
    _, captions = await _run_nvidia(monkeypatch, [*interims, (" ".join(words) + ".", True)], slow=slow)
    finals = _finals(captions)
    assert " ".join(finals).split() == [*words[:-1], words[-1] + "."], finals
    assert [len(final.split()) for final in finals] == [50, 50, 20]


@pytest.mark.anyio
async def test_a_final_with_nothing_new_clears_the_live_line(monkeypatch):
    words = [f"w{i}" for i in range(50)]
    _, captions = await _run_nvidia(monkeypatch, [(" ".join(words), False), (" ".join(words), True)])
    assert _finals(captions) == [" ".join(words)]
    assert captions[-1] == {"type": "caption", "status": "clear", "text": ""}


@pytest.mark.anyio
async def test_every_nvidia_caption_is_published_before_run_stream_returns(monkeypatch):
    """Riva results are handed over from a thread; none may still be pending once the stream has ended."""
    words = [f"w{i}" for i in range(60)]
    results = [(" ".join(words[:50]), False), (" ".join(words) + ".", True)]
    _, captions = await _run_nvidia(monkeypatch, results, slow=True)
    assert _finals(captions) == [" ".join(words[:50]), " ".join(words[50:]) + "."]


@pytest.mark.anyio
async def test_a_failed_nvidia_caption_is_logged(monkeypatch, caplog):
    with caplog.at_level(logging.ERROR, logger="portal.transcription.providers.nvidia"):
        _, captions = await _run_nvidia(monkeypatch, [("Good morning.", True)], fail=True)
    assert _finals(captions) == []
    assert "[b] NVIDIA caption failed: delivery failed" in caplog.text


@pytest.mark.anyio
async def test_a_long_nvidia_stream_does_not_keep_its_published_captions(monkeypatch):
    """A booth can stay on one Riva stream for hours: captions already published are not held until it ends."""
    handed_over = []
    submit = asyncio.run_coroutine_threadsafe

    def tracked(coro, loop):
        future = submit(coro, loop)
        handed_over.append(weakref.ref(future))
        return future

    def still_held() -> int:
        while any(ref() is not None and not ref().done() for ref in handed_over):
            time.sleep(0.01)
        gc.collect()
        return sum(ref() is not None for ref in handed_over)

    held = []
    client = _riva(bytearray(), [])

    def streaming_response_generator(self, audio_chunks, streaming_config):
        for _ in audio_chunks:
            pass
        for count in range(500):
            alternative = SimpleNamespace(transcript=f"word {count}")
            yield SimpleNamespace(results=[SimpleNamespace(alternatives=[alternative], is_final=False)])
        held.append(still_held())

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", tracked)
    monkeypatch.setattr(client.ASRService, "streaming_response_generator", streaming_response_generator)
    monkeypatch.setitem(sys.modules, "riva", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "riva.client", client)
    monkeypatch.setattr("portal.config.settings.nvidia_function_id", "fn")
    captions = []

    async def broadcast(booth_id, message):
        captions.append(message)

    pipe = AudioPipe()
    pipe.write(b"\x10\x27" * 16000)
    pipe.close()
    await asyncio.wait_for(
        NVIDIAProvider().run_stream(pipe, "en", "parakeet", ProviderConfig(api_key="nvapi-x"), broadcast, "b", None), 5
    )
    assert len(captions) == 500
    assert held[0] <= 1, held


@pytest.mark.anyio
async def test_a_stalled_nvidia_stream_publishes_its_captions_before_the_next_one_starts(monkeypatch):
    """A stream that stops reading audio is replaced once its queue fills; its last caption still comes first."""
    handed_over = threading.Event()
    client = _riva(bytearray(), [])
    streams = []

    def streaming_response_generator(self, audio_chunks, streaming_config):
        streams.append(self)
        alternative = SimpleNamespace(transcript="first." if len(streams) == 1 else "second.")
        yield SimpleNamespace(results=[SimpleNamespace(alternatives=[alternative], is_final=True)])
        handed_over.set()
        if len(streams) > 1:
            for _ in audio_chunks:
                pass

    monkeypatch.setattr(client.ASRService, "streaming_response_generator", streaming_response_generator)
    monkeypatch.setitem(sys.modules, "riva", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "riva.client", client)
    monkeypatch.setattr("portal.config.settings.nvidia_function_id", "fn")
    captions = []

    async def broadcast(booth_id, message):
        if message.get("text") == "first.":
            await asyncio.sleep(0.2)
        captions.append(message)

    pipe = AudioPipe()
    run = asyncio.create_task(
        NVIDIAProvider().run_stream(pipe, "en", "parakeet", ProviderConfig(api_key="nvapi-x"), broadcast, "b", None)
    )
    assert await asyncio.wait_for(asyncio.to_thread(handed_over.wait, 5), 6)
    pipe.write(b"\0" * 4096 * 110)
    pipe.close()
    await asyncio.wait_for(run, 5)
    assert len(streams) == 2
    assert _finals(captions) == ["first.", "second."]


@pytest.mark.anyio
async def test_handle_partial_says_whether_the_limits_made_it_final():
    async def broadcast(*args):
        pass

    aggregator = CaptionAggregator(broadcast)
    assert await aggregator.handle_partial("b", "") is False
    assert await aggregator.handle_partial("b", "a few words") is False
    assert await aggregator.handle_partial("b", " ".join(["word"] * 50)) is True
    assert await aggregator.handle_partial("b", " ".join(["word"] * 50), finalize_on_limit=False) is False


class _ScribeSocket:
    """An ElevenLabs realtime session that replays ``messages`` once the audio has been sent."""

    def __init__(self, messages: list[dict]):
        self.messages = [json.dumps(message) for message in messages]
        self.committed = asyncio.Event()

    def connect(self, url, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        return json.dumps({"message_type": "session_started"})

    async def send(self, raw):
        if json.loads(raw).get("commit"):
            self.committed.set()

    def __aiter__(self):
        return self._replay()

    async def _replay(self):
        await self.committed.wait()
        for message in self.messages:
            yield message
        await asyncio.Future()


async def _run_elevenlabs(monkeypatch, messages: list[dict], *, slow: bool = False) -> list:
    async def no_terms(room_id):
        return []

    monkeypatch.setattr(websockets, "connect", _ScribeSocket(messages).connect)
    monkeypatch.setattr(elevenlabs, "load_keyterms", no_terms)
    monkeypatch.setattr(elevenlabs, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 1.0)
    pipe = AudioPipe()
    pipe.write(b"\x10\x27" * 16000)
    pipe.close()
    captions = []

    async def broadcast(booth_id, message):
        if slow and message.get("status") == "final":
            await asyncio.sleep(0.02)
        captions.append(message)

    await asyncio.wait_for(
        elevenlabs.ElevenLabsProvider().run_stream(
            pipe, "en", "scribe_v2_realtime", ProviderConfig("key"), broadcast, "b", None
        ),
        5,
    )
    return captions


@pytest.mark.anyio
@pytest.mark.parametrize("slow", [False, True])
async def test_a_long_elevenlabs_segment_is_split_once_not_repeated(monkeypatch, slow):
    """Scribe's partial transcript is the whole segment so far, and the commit repeats all of it."""
    words = [f"w{i}" for i in range(120)]
    partials = [{"message_type": "partial_transcript", "text": " ".join(words[:count])} for count in range(5, 121, 5)]
    commit = {"message_type": "committed_transcript", "text": " ".join(words) + "."}
    finals = _finals(await _run_elevenlabs(monkeypatch, [*partials, commit], slow=slow))
    assert " ".join(finals).split() == [*words[:-1], words[-1] + "."], finals
    assert [len(final.split()) for final in finals] == [50, 50, 20]


@pytest.mark.anyio
async def test_a_short_elevenlabs_segment_is_published_as_committed(monkeypatch):
    messages = [
        {"message_type": "partial_transcript", "text": "Good"},
        {"message_type": "partial_transcript", "text": ""},
        {"message_type": "committed_transcript", "text": "Good morning."},
        {"message_type": "committed_transcript", "text": ""},
    ]
    captions = await _run_elevenlabs(monkeypatch, messages)
    assert _finals(captions) == ["Good morning."]
    assert captions[-1] == {"type": "caption", "status": "clear", "text": ""}


async def _running_finals(monkeypatch, steps: list[tuple[str, float, bool]]) -> list[str]:
    """Feed whole-segment-so-far results through RunningTranscript at the given times."""

    clock = [0.0]
    monkeypatch.setattr(aggregator_module.time, "time", lambda: clock[0])
    captions = []

    async def broadcast(booth_id, message):
        captions.append(message)

    running = aggregator_module.RunningTranscript(aggregator_module.CaptionAggregator(broadcast), "b")
    for text, at, final in steps:
        clock[0] = at
        await (running.final(text) if final else running.interim(text))
    return _finals(captions)


@pytest.mark.anyio
async def test_a_long_segment_without_spaces_keeps_the_text_after_the_cut(monkeypatch):
    """Japanese, Chinese and Thai don't put spaces between words, so the cut can fall inside one token."""
    steps = [("今日は", 0.0, False), ("今日は良い天気", 16.0, False), ("今日は良い天気ですね", 17.0, False)]
    finals = await _running_finals(monkeypatch, [*steps, ("今日は良い天気ですね。", 18.0, True)])
    assert finals == ["今日は良い天気", "ですね。"]


@pytest.mark.anyio
async def test_unspaced_text_that_grows_onto_a_number_after_the_cut_is_kept(monkeypatch):
    """The cut token can end in a digit or Latin letter, and the text that grows onto it is still new."""
    steps = [("今日は", 0.0, False), ("今日は2026", 16.0, False), ("今日は2026年です", 17.0, False)]
    finals = await _running_finals(monkeypatch, [*steps, ("今日は2026年です。", 18.0, True)])
    assert finals == ["今日は2026", "年です。"]
    steps = [("今日は", 0.0, False), ("今日はAB", 16.0, False)]
    assert await _running_finals(monkeypatch, [*steps, ("今日はABC", 18.0, True)]) == ["今日はAB", "C"]


@pytest.mark.anyio
async def test_punctuation_a_final_adds_to_the_cut_token_is_not_a_caption_of_its_own(monkeypatch):
    """The cut caption is already out, so a full stop the final puts on its last token would go out alone."""
    steps = [("今日は", 0.0, False), ("今日は良い天気ですね", 16.0, False), ("今日は良い天気ですね。", 17.0, True)]
    assert await _running_finals(monkeypatch, steps) == ["今日は良い天気ですね"]
    words = " ".join(f"w{i}" for i in range(50))
    assert await _running_finals(monkeypatch, [(words, 0.0, False), (words + ".", 1.0, True)]) == [words]
    # Thai vowel and tone marks are not punctuation: what grew onto the cut token is still text.
    steps = [("ส", 0.0, False), ("สว", 16.0, False), ("สวัสดี", 17.0, True)]
    assert await _running_finals(monkeypatch, steps) == ["สว", "ัสดี"]


@pytest.mark.anyio
async def test_a_word_that_grows_after_the_cut_is_not_split(monkeypatch):
    """In a spaced language the published word is kept whole, as before: no "d" caption from "Goo" to "Good"."""
    steps = [("Goo", 0.0, False), ("Goo", 16.0, False), ("Good morning", 17.0, False), ("Good morning.", 18.0, True)]
    assert await _running_finals(monkeypatch, steps) == ["Goo", "morning."]


@pytest.mark.anyio
async def test_interim_words_the_final_drops_after_the_cut_are_not_published(monkeypatch):
    """Riva can revise interim words. Once the limit published a prefix, the final decides what follows it."""
    words = " ".join(f"w{i}" for i in range(50))
    steps = [(words, 0.0, False), (words + " phantom", 1.0, False), (words, 2.0, True)]
    assert await _running_finals(monkeypatch, steps) == [words]
    steps = [(words, 0.0, False), (words + " phantom", 1.0, False), (words + ".", 2.0, True)]
    assert await _running_finals(monkeypatch, steps) == [words]
    # An empty final says nothing about them, so the pending words are still published, as on dev.
    steps = [(words, 0.0, False), (words + " more", 1.0, False), ("", 2.0, True)]
    assert await _running_finals(monkeypatch, steps) == [words, "more"]
    assert await _running_finals(monkeypatch, [("Good", 0.0, False), ("", 1.0, True)]) == ["Good"]


@pytest.mark.parametrize(
    ("language", "words", "segment_text", "expected"),
    [
        (
            "th",
            [
                _Word("ส", 0.1),
                _Word("ว", 0.2),
                _Word("ั", 0.3),
                _Word("ส", 0.4),
                _Word("ด", 0.5),
                _Word("ี", 0.6),
            ],
            "สวัสดี",
            "สวัสดี",
        ),
        (
            "ja",
            [_Word("今日", 0.5), _Word("は", 0.8), _Word("世界", 1.2)],
            "今日は世界",
            "今日は世界",
        ),
    ],
)
def test_local_whisper_preserves_non_spaced_token_spacing(
    language: str, words: list[_Word], segment_text: str, expected: str
) -> None:
    """Issue #1400: Whisper sub-word pieces for languages without word spaces
    (Thai, Japanese, Chinese) must not be broken apart by injected spaces."""
    provider = LocalProvider()
    mock_segment = MagicMock()
    mock_segment.words = words
    mock_segment.text = segment_text

    mock_model = MagicMock()
    mock_model.transcribe.return_value = ([mock_segment], None)

    with patch("portal.transcription.providers.local.get_model", return_value=mock_model):
        audio_data = np.zeros(16000, dtype=np.float32)
        assert provider._run_inference(audio_data, language, "tiny", None, overlap_seconds=0.0) == expected


def test_local_whisper_retains_english_word_spacing() -> None:
    """Standard English Whisper tokens with leading spaces must preserve word separation."""
    provider = LocalProvider()
    en_words = [_Word(" Welcome", 0.5), _Word(" to", 1.0), _Word(" VoxBento", 1.5)]
    mock_segment_en = MagicMock()
    mock_segment_en.words = en_words
    mock_segment_en.text = " Welcome to VoxBento"

    mock_model = MagicMock()
    mock_model.transcribe.return_value = ([mock_segment_en], None)

    with patch("portal.transcription.providers.local.get_model", return_value=mock_model):
        audio_data = np.zeros(16000, dtype=np.float32)
        assert provider._run_inference(audio_data, "en", "tiny", None, overlap_seconds=0.0) == "Welcome to VoxBento"


def test_local_whisper_fallback_when_segment_words_absent() -> None:
    """When word-level timestamps are not provided, segment text is preserved directly."""
    provider = LocalProvider()
    mock_segment = MagicMock()
    mock_segment.words = None
    mock_segment.text = " ข้อความทดสอบ "

    mock_model = MagicMock()
    mock_model.transcribe.return_value = ([mock_segment], None)

    with patch("portal.transcription.providers.local.get_model", return_value=mock_model):
        audio_data = np.zeros(16000, dtype=np.float32)
        assert provider._run_inference(audio_data, "th", "tiny", None, overlap_seconds=0.0) == "ข้อความทดสอบ"


def _make_vad_sequence(probs: list[float]):
    """Deterministic fake VAD callable consuming probabilities in frame order."""
    it = iter(probs)

    def vad(batch: bytes) -> list[float]:
        from portal.transcription.providers.local import VAD_FRAME_BYTES

        n = len(batch) // VAD_FRAME_BYTES
        return [next(it, 0.0) for _ in range(n)]

    return vad


def test_acoustic_segmenter_emits_immediately_on_natural_pause_with_preroll() -> None:
    """Short speech + natural pause dispatches well before 3 seconds and keeps pre-speech padding."""
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter

    # 4 silence frames (tagged with distinct bytes), 10 speech frames (~320 ms), 13 silence frames (~416 ms)
    probs = [0.05] * 4 + [0.9] * 10 + [0.05] * 13
    seg = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs),
        pre_speech_pad_frames=3,
        min_speech_start_frames=2,
        min_speech_frames=8,
        silence_end_frames=13,
        interim_first_frames=0,
    )
    # Tag frame index into the first byte of each frame to verify pre-roll retention.
    pcm = b"".join(bytes([i % 251]) * VAD_FRAME_BYTES for i in range(len(probs)))
    emitted = seg.push(pcm)

    assert len(emitted) == 1
    assert emitted[0].is_natural_pause is True
    assert emitted[0].is_clean_boundary is True
    assert emitted[0].is_interim is False
    # 3 pre-roll frames (indices 1, 2, 3) + 10 speech frames + 13 silence frames = 26 frames (~0.83 s)
    assert len(emitted[0].audio) == 26 * VAD_FRAME_BYTES
    assert emitted[0].audio[0] == 1  # frame 0 rolled out of 3-frame pre-roll; frame 1 kept


def test_acoustic_segmenter_skips_silence_and_single_frame_clicks() -> None:
    """Pure silence and isolated 1-frame spikes produce zero segments."""
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter

    probs = [0.02] * 20 + [0.95] + [0.02] * 30
    seg = AcousticSegmenter(vad_fn=_make_vad_sequence(probs), interim_first_frames=0)
    pcm = b"\x00" * (len(probs) * VAD_FRAME_BYTES)

    assert seg.push(pcm) == []
    assert seg.flush() == []


def test_acoustic_segmenter_enforces_soft_and_hard_caps_on_continuous_speech() -> None:
    """Uninterrupted speech splits cleanly on a micro-pause after soft cap and forces cut at hard cap."""
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter

    # Case 1: soft cap (20 frames) + 4-frame micro-pause -> clean boundary split, then 6 more silence frames -> pause sentinel
    probs_soft = [0.9] * 10 + [0.05] * 4 + [0.9] * 8 + [0.05] * 4 + [0.05] * 6
    seg_soft = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs_soft),
        soft_max_speech_frames=20,
        hard_max_speech_frames=40,
        micro_pause_frames=4,
        silence_end_frames=10,
        interim_first_frames=0,
    )
    assert seg_soft.push(b"\x01" * (14 * VAD_FRAME_BYTES)) == []
    out_soft = seg_soft.push(b"\x01" * ((len(probs_soft) - 14) * VAD_FRAME_BYTES))
    assert len(out_soft) == 2
    assert len(out_soft[0].audio) == 26 * VAD_FRAME_BYTES
    assert out_soft[0].is_natural_pause is False
    assert out_soft[0].is_clean_boundary is True
    assert out_soft[1].audio == b"" and out_soft[1].is_natural_pause is True

    # Case 2: zero pauses -> hard cap forces overlap cut (is_clean_boundary=False)
    probs_hard = [0.9] * 40
    seg_hard = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs_hard),
        soft_max_speech_frames=20,
        hard_max_speech_frames=30,
        interim_first_frames=0,
    )
    out_hard = seg_hard.push(b"\x02" * (len(probs_hard) * VAD_FRAME_BYTES))
    assert len(out_hard) == 1
    assert out_hard[0].is_natural_pause is False
    assert out_hard[0].is_clean_boundary is False
    # Remaining 10 frames flush cleanly on EOF.
    flushed = seg_hard.flush()
    assert len(flushed) == 1
    assert flushed[0].is_natural_pause is True


@pytest.mark.anyio
async def test_local_run_stream_finalizes_short_utterance_on_natural_pause_and_guards_forced_cut() -> None:
    """run_stream finalizes short (<5 word) utterances at pauses and prevents boundary stubs on forced cuts."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter

    # 1) Short 3-word utterance + pause -> must emit final immediately via handle_clear.
    probs_short = [0.9] * 10 + [0.05] * 13
    fake_segmenter = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs_short),
        silence_end_frames=13,
        min_speech_frames=8,
        interim_first_frames=0,
    )

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            return [_Segment(_Word(" Thank", 0.1), _Word(" you", 0.2), _Word(" all", 0.3))], None

    captions: list[dict] = []

    async def broadcast(booth_id, msg):
        if isinstance(msg, dict):
            captions.append(msg)

    pipe = AudioPipe()
    pipe.write(b"\x00" * (len(probs_short) * VAD_FRAME_BYTES))
    pipe.close()

    with (
        patch.object(local_mod, "AcousticSegmenter", return_value=fake_segmenter),
        patch.object(local_mod, "get_model", return_value=FakeModel()),
    ):
        await LocalProvider().run_stream(pipe, "en", "tiny", ProviderConfig(None), broadcast, "b")

    assert _finals(captions) == ["Thank you all"]

    # 2) Forced mid-speech cut trims chopped right-edge word and emits it whole once in next chunk.
    probs_forced = [0.9] * 50  # hard cap at 35 -> forced cut + 15 frames flushed on EOF
    forced_seg = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs_forced),
        soft_max_speech_frames=20,
        hard_max_speech_frames=35,
        pre_speech_pad_frames=0,
        interim_first_frames=0,
    )
    call_idx = 0

    class BoundaryModel:
        def transcribe(self, audio, **kwargs):
            nonlocal call_idx
            call_idx += 1
            dur = len(audio) / 16000.0
            if call_idx == 1:
                # Word "tech-" ends within right-edge guard (dur - 0.05s) and must be held back.
                return [_Segment(_Word(" renewable", 0.4), _Word(" energy", 0.8), _Word(" tech", dur - 0.05))], None
            # Second chunk includes 1.0s overlap; "energy" ends inside skip cutoff, "technology." comes after.
            return [
                _Segment(
                    _Word(" renewable", 0.25),
                    _Word(" energy", 0.68),
                    _Word(" technology.", 1.15),
                )
            ], None

    captions2: list[dict] = []

    async def broadcast2(booth_id, msg):
        if isinstance(msg, dict):
            captions2.append(msg)

    pipe2 = AudioPipe()
    pipe2.write(b"\x00" * (len(probs_forced) * VAD_FRAME_BYTES))
    pipe2.close()

    with (
        patch.object(local_mod, "AcousticSegmenter", return_value=forced_seg),
        patch.object(local_mod, "get_model", return_value=BoundaryModel()),
    ):
        await LocalProvider().run_stream(pipe2, "en", "tiny", ProviderConfig(None), broadcast2, "b")

    assert _finals(captions2) == ["renewable energy technology."]


async def _capture_after_preview(frame_count: int, expected: str) -> list[dict]:
    """Keep the pipe open until the specific preview has reached the client."""
    captions: list[dict] = []
    shown = asyncio.Event()

    async def broadcast(booth_id, msg):
        if isinstance(msg, dict):
            captions.append(msg)
            if msg.get("status") == "partial" and msg.get("preview_id") and msg.get("text") == expected:
                shown.set()

    pipe = AudioPipe()
    task = asyncio.create_task(LocalProvider().run_stream(pipe, "en", "tiny", ProviderConfig(None), broadcast, "b"))
    try:
        pipe.write(bytes(25 * local_provider.VAD_FRAME_BYTES))
        await asyncio.wait_for(shown.wait(), timeout=5)
        pipe.write(bytes((frame_count - 25) * local_provider.VAD_FRAME_BYTES))
    finally:
        pipe.close()
        await asyncio.wait_for(task, timeout=5)
    return captions


@pytest.mark.anyio
async def test_local_run_stream_skips_interim_when_busy_and_does_not_duplicate_finals() -> None:
    """Interim previews emit live partial updates without duplicating words into final captions."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import AcousticSegmenter

    # 35 speech frames (triggers interim at frame 20) + 13 silence frames -> natural pause commit
    probs = [0.9] * 35 + [0.05] * 13
    seg = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs),
        interim_first_frames=20,
        interim_interval_frames=50,
        silence_end_frames=13,
        soft_max_speech_frames=80,
        hard_max_speech_frames=100,
    )
    beam_sizes: list[int] = []

    class PreviewModel:
        def transcribe(self, audio, **kwargs):
            beam_sizes.append(kwargs.get("beam_size", 5))
            if kwargs.get("beam_size") == 1:
                return [SimpleNamespace(text="Welcome to", words=None, no_speech_prob=0.05)], None
            return [_Segment(_Word(" Welcome", 0.2), _Word(" to", 0.4), _Word(" VoxBento.", 0.8))], None

    with (
        patch.object(local_mod, "AcousticSegmenter", return_value=seg),
        patch.object(local_mod, "get_model", return_value=PreviewModel()),
    ):
        captions = await _capture_after_preview(len(probs), "Welcome to")

    assert _finals(captions) == ["Welcome to VoxBento."]
    assert any(c.get("status") == "partial" and c.get("text") == "Welcome to" for c in captions)
    assert 1 in beam_sizes and 5 in beam_sizes


def test_acoustic_segmenter_keeps_short_224ms_command_while_filtering_brief_clicks() -> None:
    """7 speech frames (224 ms) + 13 silence frames (416 ms) must emit; 1-4 frame clicks must be ignored."""
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter

    # Brief 1-frame, 2-frame, and 4-frame noise bursts separated by silence -> all rejected.
    click_probs = [0.02] * 5 + [0.9] * 1 + [0.02] * 15 + [0.9] * 2 + [0.02] * 15 + [0.9] * 4 + [0.02] * 15
    seg_clicks = AcousticSegmenter(vad_fn=_make_vad_sequence(click_probs), interim_first_frames=0)
    assert seg_clicks.push(b"\x01" * (len(click_probs) * VAD_FRAME_BYTES)) == []
    assert seg_clicks.flush() == []

    # 7 speech frames (224 ms) + 13 silence frames (416 ms) -> emitted as natural pause segment.
    short_cmd_probs = [0.02] * 4 + [0.9] * 7 + [0.02] * 13
    seg_cmd = AcousticSegmenter(vad_fn=_make_vad_sequence(short_cmd_probs), interim_first_frames=0)
    emitted = seg_cmd.push(b"\x02" * (len(short_cmd_probs) * VAD_FRAME_BYTES))
    assert len(emitted) == 1
    assert emitted[0].is_natural_pause is True
    assert emitted[0].is_clean_boundary is True
    assert len(emitted[0].audio) > 0


@pytest.mark.anyio
@pytest.mark.parametrize("end_mode", ["silence", "eof"])
@pytest.mark.parametrize("hard_cap_frames", [None, 148])
async def test_local_run_stream_hard_cut_followed_by_silence_or_eof_preserves_final_word(
    end_mode: str, hard_cap_frames: int | None
) -> None:
    """Speech frames triggering a hard cut (default cap or 148 frames) followed immediately by
    silence or EOF must transcribe the right-edge held-back word once, without dropping or duplicating it."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import (
        HARD_MAX_SPEECH_FRAMES,
        SILENCE_END_FRAMES,
        VAD_FRAME_BYTES,
        AcousticSegmenter,
    )

    cap = HARD_MAX_SPEECH_FRAMES if hard_cap_frames is None else hard_cap_frames
    probs = [0.9] * cap
    if end_mode == "silence":
        probs += [0.02] * SILENCE_END_FRAMES

    seg = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs),
        pre_speech_pad_frames=0,
        hard_max_speech_frames=cap,
        interim_first_frames=0,
    )
    calls = 0

    speech = np.arange(cap * 512, dtype=np.int16)
    expected_tail = speech[-16000:].astype(np.float32) / 32768.0

    class TailGuardModel:
        def transcribe(self, audio, **kwargs):
            nonlocal calls
            calls += 1
            dur = len(audio) / 16000.0
            if calls == 1:
                # "worldwide." ends inside the 0.22 s right-edge guard and is held back.
                return [
                    _Segment(
                        _Word(" creating", max(0.2, dur - 1.2)),
                        _Word(" new", max(0.5, dur - 0.7)),
                        _Word(" jobs", max(0.8, dur - 0.35)),
                        _Word(" worldwide.", dur - 0.05),
                    )
                ], None
            # Second call receives the 1.0 s overlap + silence tail; "jobs" is inside skip_seconds,
            # while "worldwide." extends past it and must be emitted exactly once.
            np.testing.assert_array_equal(audio[:16000], expected_tail)
            assert audio.size > 16000 and not audio[16000:].any()
            return [
                _Segment(
                    _Word(" new", 0.30),
                    _Word(" jobs", 0.65),
                    _Word(" worldwide.", 0.96),
                )
            ], None

    captions: list[dict] = []

    async def broadcast(booth_id, msg):
        if isinstance(msg, dict):
            captions.append(msg)

    pipe = AudioPipe()
    pipe.write(speech.tobytes() + bytes((len(probs) - cap) * VAD_FRAME_BYTES))
    pipe.close()

    with (
        patch.object(local_mod, "AcousticSegmenter", return_value=seg),
        patch.object(local_mod, "get_model", return_value=TailGuardModel()),
    ):
        await LocalProvider().run_stream(pipe, "en", "tiny", ProviderConfig(None), broadcast, "b")

    assert calls == 2
    assert _finals(captions) == ["creating new jobs worldwide."]


@pytest.mark.anyio
async def test_local_run_stream_handles_multilingual_unspaced_and_noise_interspersed() -> None:
    """Mixed noise + short unspaced CJK utterances emit clean finals with zero hallucination calls on noise."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter

    # Noise + 2-frame click + 7-frame Chinese command + pause + 12-frame sentence + pause + trailing noise
    probs = [0.02] * 10 + [0.9] * 2 + [0.02] * 15 + [0.9] * 7 + [0.02] * 13 + [0.9] * 12 + [0.02] * 13 + [0.02] * 10
    seg = AcousticSegmenter(vad_fn=_make_vad_sequence(probs), interim_first_frames=0)
    responses = iter(
        [
            [SimpleNamespace(text="開始。", words=None, no_speech_prob=0.05)],
            [SimpleNamespace(text="今天會議正式開始。", words=None, no_speech_prob=0.05)],
        ]
    )
    infer_count = 0

    class CjkModel:
        def transcribe(self, audio, **kwargs):
            nonlocal infer_count
            infer_count += 1
            return next(responses), None

    captions: list[dict] = []

    async def broadcast(booth_id, msg):
        if isinstance(msg, dict):
            captions.append(msg)

    pipe = AudioPipe()
    pipe.write(b"\x00" * (len(probs) * VAD_FRAME_BYTES))
    pipe.close()

    with (
        patch.object(local_mod, "AcousticSegmenter", return_value=seg),
        patch.object(local_mod, "get_model", return_value=CjkModel()),
    ):
        await LocalProvider().run_stream(pipe, "zh", "tiny", ProviderConfig(None), broadcast, "b-zh")

    assert infer_count == 2
    assert _finals(captions) == ["開始。", "今天會議正式開始。"]


@pytest.mark.anyio
async def test_local_run_stream_multi_stream_isolation_and_interim_throttling() -> None:
    """Concurrent booths isolate state, throttle interims while another booth is inferring, and emit cleanly."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter

    provider = LocalProvider()
    interim_calls = 0
    commit_calls = 0

    class SharedSlowModel:
        def transcribe(self, audio, **kwargs):
            nonlocal interim_calls, commit_calls
            lang = kwargs.get("language")
            if kwargs.get("beam_size") == 1:
                interim_calls += 1
                time.sleep(0.03)
                return [SimpleNamespace(text=f"preview-{lang}", words=None, no_speech_prob=0.05)], None
            commit_calls += 1
            time.sleep(0.05)
            return [SimpleNamespace(text=f"Final caption for {lang} stream.", words=None, no_speech_prob=0.05)], None

    langs = ["en", "fr", "zh"]
    probs = [0.9] * 40 + [0.02] * 13
    segmenters = iter(
        [
            AcousticSegmenter(
                vad_fn=_make_vad_sequence(probs),
                interim_first_frames=20,
                interim_interval_frames=80,
                silence_end_frames=13,
            )
            for _ in langs
        ]
    )
    per_booth: dict[str, list[dict]] = {lang: [] for lang in langs}

    async def run_one(lang: str) -> None:
        pipe = AudioPipe()

        async def broadcast(booth_id, msg):
            if isinstance(msg, dict):
                per_booth[lang].append(msg)

        task = asyncio.create_task(
            provider.run_stream(pipe, lang, "tiny", ProviderConfig(None), broadcast, f"booth-{lang}")
        )
        pipe.write(b"\x00" * (25 * VAD_FRAME_BYTES))
        await asyncio.sleep(0.02)
        pipe.write(b"\x00" * ((len(probs) - 25) * VAD_FRAME_BYTES))
        pipe.close()
        await asyncio.wait_for(task, timeout=5)

    with (
        patch.object(local_mod, "AcousticSegmenter", side_effect=lambda **kwargs: next(segmenters)),
        patch.object(local_mod, "get_model", return_value=SharedSlowModel()),
    ):
        await asyncio.gather(*(run_one(lang) for lang in langs))

    assert commit_calls == 3
    # Global concurrency gate ensures not all 3 simultaneous booths pile up overlapping interims.
    assert interim_calls <= 2
    for lang in langs:
        assert _finals(per_booth[lang]) == [f"Final caption for {lang} stream."]


def test_overlap_boundary_alignment_verifies_timestamps_and_preserves_genuine_repeats() -> None:
    """Overlap deduplication requires same-utterance acoustic timestamp overlap inside the
    re-heard overlap window; genuine repeats (at 1.05s/1.15s or distinct earlier times) are kept."""
    from portal.transcription.providers.local import _strip_overlap_boundary_duplicates, _TimedAlignmentUnit

    class TimedWord:
        def __init__(self, word: str, start: float, end: float) -> None:
            self.word, self.start, self.end = word, start, end

    # 1) Slow counting across forced cut: drifted '3, 4' acoustically overlap prior '3, 4' -> stripped.
    prev_count = [
        _TimedAlignmentUnit("2", 0.05, 0.25),
        _TimedAlignmentUnit("3", 0.30, 0.55),
        _TimedAlignmentUnit("4", 0.60, 0.77),
    ]
    words_count = [
        TimedWord(" 3,", 0.35, 0.65),
        TimedWord(" 4,", 0.68, 0.92),
        TimedWord(" 5,", 1.05, 1.35),
        TimedWord(" 6", 1.45, 1.75),
    ]
    assert "".join(_strip_overlap_boundary_duplicates(prev_count, words_count, 1.0)).strip() == "5, 6"

    # 1b) Slow counting with genuine repeated digit right after 1.0s overlap ('4' at 1.05s) -> preserved!
    words_repeat_digit = [TimedWord(" 4,", 1.05, 1.30), TimedWord(" 5", 1.40, 1.65)]
    assert "".join(_strip_overlap_boundary_duplicates(prev_count, words_repeat_digit, 1.0)).strip() == "4, 5"

    # 2) Unspaced Chinese DTW-drifted duplicate ('注意' at [0.0, 0.39] vs [0.0, 0.48]) -> '一點'.
    prev_zh = [_TimedAlignmentUnit("注", 0.00, 0.11), _TimedAlignmentUnit("意", 0.11, 0.39)]
    words_zh_dup = [TimedWord("注意", 0.00, 0.48), TimedWord("一點", 0.48, 0.82)]
    assert "".join(_strip_overlap_boundary_duplicates(prev_zh, words_zh_dup, 1.0)) == "一點"

    # 2b) Merged CJK token ('注意一點') where '注意' acoustically overlaps prev '注意' -> '一點'.
    words_zh_merged = [TimedWord("注意一點", 0.00, 0.82)]
    assert "".join(_strip_overlap_boundary_duplicates(prev_zh, words_zh_merged, 1.0)) == "一點"

    # 3) Genuine 'No, no' right after 1.0s overlap (at 1.05s and 1.15s) -> NEVER deleted!
    prev_no = [_TimedAlignmentUnit("no", 0.35, 0.68)]
    assert "".join(_strip_overlap_boundary_duplicates(prev_no, [TimedWord(" no.", 1.05, 1.32)], 1.0)).strip() == "no."
    assert "".join(_strip_overlap_boundary_duplicates(prev_no, [TimedWord(" no.", 1.15, 1.42)], 1.0)).strip() == "no."
    # Even inside the 1.0s overlap window, a second 'no' starting after [0.35, 0.68] ended is preserved!
    assert "".join(_strip_overlap_boundary_duplicates(prev_no, [TimedWord(" no.", 0.78, 1.05)], 1.0)).strip() == "no."

    # 3b) 'No, no, no': 2nd 'no' drifted past skip_seconds while 3rd 'no' is genuine -> strip ONLY 2nd 'no'!
    prev_no_no = [_TimedAlignmentUnit("no", 0.10, 0.35), _TimedAlignmentUnit("no", 0.45, 0.70)]
    words_no_drifted_plus_new = [TimedWord(" no,", 0.50, 0.78), TimedWord(" no.", 0.90, 1.18)]
    assert "".join(_strip_overlap_boundary_duplicates(prev_no_no, words_no_drifted_plus_new, 1.0)).strip() == "no."

    # 4) Genuine 'Wait, wait' across boundary (1.05s) and inside overlap without acoustic overlap -> preserved!
    prev_wait = [_TimedAlignmentUnit("wait", 0.25, 0.55)]
    assert (
        "".join(_strip_overlap_boundary_duplicates(prev_wait, [TimedWord(" wait.", 1.05, 1.35)], 1.0)).strip()
        == "wait."
    )
    assert (
        "".join(_strip_overlap_boundary_duplicates(prev_wait, [TimedWord(" wait.", 0.68, 0.98)], 1.0)).strip()
        == "wait."
    )

    # 5) Genuine Chinese repeated words ('好好', '等等', '注意，注意') across boundary & inside overlap -> preserved!
    prev_hao = [_TimedAlignmentUnit("好", 0.50, 0.72)]
    assert "".join(_strip_overlap_boundary_duplicates(prev_hao, [TimedWord("好", 0.74, 0.96)], 1.0)) == "好"
    assert "".join(_strip_overlap_boundary_duplicates(prev_hao, [TimedWord("好", 1.05, 1.28)], 1.0)) == "好"
    prev_deng = [_TimedAlignmentUnit("等", 0.45, 0.70)]
    assert "".join(_strip_overlap_boundary_duplicates(prev_deng, [TimedWord("等", 0.75, 1.00)], 1.0)) == "等"
    assert "".join(_strip_overlap_boundary_duplicates(prev_zh, [TimedWord("注意", 0.65, 0.98)], 1.0)) == "注意"
    assert "".join(_strip_overlap_boundary_duplicates(prev_zh, [TimedWord("注意", 1.05, 1.38)], 1.0)) == "注意"

    # 6) Clean boundary (no overlap) -> untouched.
    assert "".join(_strip_overlap_boundary_duplicates([], words_no_drifted_plus_new, 0.0)).strip() == "no, no."


@pytest.mark.anyio
async def test_local_run_stream_forced_cut_preserves_boundary_repeats_and_strips_same_utterance_drift() -> None:
    """End-to-end forced-cut stream test: a genuine repeat starting at 1.05s (just past the 1.0s
    overlap) is preserved, while a DTW-drifted duplicate of the same utterance is stripped."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter

    class TimedWord:
        def __init__(self, word: str, start: float, end: float) -> None:
            self.word, self.start, self.end = word, start, end

    async def run_boundary_case(lang: str, chunk1_words, chunk2_words) -> list[str]:
        probs = [0.9] * 50  # hard cap at 35 frames (1.12s) -> forced cut + 15 frames on EOF
        seg = AcousticSegmenter(
            vad_fn=_make_vad_sequence(probs),
            soft_max_speech_frames=20,
            hard_max_speech_frames=35,
            pre_speech_pad_frames=0,
            interim_first_frames=0,
        )
        call_no = 0

        class BoundaryTimedModel:
            def transcribe(self, audio, **kwargs):
                nonlocal call_no
                call_no += 1
                words = chunk1_words(len(audio) / 16000.0) if call_no == 1 else chunk2_words(len(audio) / 16000.0)
                return [_Segment(*words)], None

        captions: list[dict] = []

        async def broadcast(booth_id, msg):
            if isinstance(msg, dict):
                captions.append(msg)

        pipe = AudioPipe()
        pipe.write(b"\x00" * (len(probs) * VAD_FRAME_BYTES))
        pipe.close()
        with (
            patch.object(local_mod, "AcousticSegmenter", return_value=seg),
            patch.object(local_mod, "get_model", return_value=BoundaryTimedModel()),
        ):
            await LocalProvider().run_stream(pipe, lang, "tiny", ProviderConfig(None), broadcast, "b")
        return _finals(captions)

    # Case A: Genuine "No, no" and "Wait, wait" where the 2nd word begins at 1.05s (just past 1.0s overlap).
    finals_no = await run_boundary_case(
        "en",
        lambda dur: [TimedWord(" Wait,", 0.10, 0.40), TimedWord(" No,", dur - 0.65, dur - 0.30)],
        lambda dur: [TimedWord(" No,", 0.35, 0.70), TimedWord(" no.", 1.05, 1.35)],
    )
    assert finals_no == ["Wait, No, no."]

    finals_wait = await run_boundary_case(
        "en",
        lambda dur: [TimedWord(" Please", 0.05, 0.35), TimedWord(" wait,", dur - 0.60, dur - 0.30)],
        lambda dur: [TimedWord(" wait,", 0.40, 0.70), TimedWord(" wait.", 1.15, 1.42)],
    )
    assert finals_wait == ["Please wait, wait."]

    # Case B: Genuine Chinese "注意，注意" where 2nd "注意" starts at 1.05s -> both preserved!
    finals_zh_repeat = await run_boundary_case(
        "zh",
        lambda dur: [TimedWord("請", 0.05, 0.35), TimedWord("注意", dur - 0.65, dur - 0.30)],
        lambda dur: [TimedWord("注意", 0.35, 0.70), TimedWord("注意", 1.05, 1.40)],
    )
    assert finals_zh_repeat == ["請注意 注意"]

    # Case C: DTW-drifted duplicate Chinese "注意" (same acoustic span shifted +80ms) -> stripped to "一點"!
    finals_zh_drift = await run_boundary_case(
        "zh",
        lambda dur: [
            TimedWord("最好", 0.05, 0.40),
            TimedWord("注意", dur - 0.85, dur - 0.55),
            TimedWord("一點", dur - 0.55, dur - 0.10),  # held back by 0.22s right-edge guard
        ],
        lambda dur: [TimedWord("注意", 0.18, 0.54), TimedWord("一點", 0.54, 0.90)],
    )
    assert finals_zh_drift == ["最好注意 一點"]


@pytest.mark.anyio
async def test_local_run_stream_prioritizes_commits_over_pending_interims_and_bounds_decoding() -> None:
    """Streaming commits use bounded temperature=0.0 decoding (at most one 0.2 retry on loop)
    and strictly preempt any queued interim preview."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import SILENCE_END_FRAMES, VAD_FRAME_BYTES, AcousticSegmenter

    probs = [0.9] * 40 + [0.02] * SILENCE_END_FRAMES
    seg = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs),
        interim_first_frames=20,
        silence_end_frames=SILENCE_END_FRAMES,
        soft_max_speech_frames=80,
        hard_max_speech_frames=100,
    )
    recorded_options: list[dict] = []

    class LoopOnceModel:
        def transcribe(self, audio, **kwargs):
            recorded_options.append(dict(kwargs))
            if len(recorded_options) == 1:
                # Simulate a compression-ratio repetition loop at temp=0.0 -> triggers single 0.2 retry.
                return [
                    SimpleNamespace(
                        text="loop loop loop",
                        words=None,
                        compression_ratio=3.2,
                        avg_logprob=-0.4,
                        no_speech_prob=0.05,
                    )
                ], None
            return [
                SimpleNamespace(
                    text="Clean bounded recovery.",
                    words=None,
                    compression_ratio=1.1,
                    avg_logprob=-0.2,
                    no_speech_prob=0.05,
                )
            ], None

    captions: list[dict] = []

    async def broadcast(booth_id, msg):
        if isinstance(msg, dict):
            captions.append(msg)

    # The reader queues a preview then supersedes it with a commit before yielding.
    # Hold EOF back so clearing pending work at shutdown cannot make the test pass.
    pipe = AudioPipe()
    pipe.write(b"\x00" * (len(probs) * VAD_FRAME_BYTES))

    with (
        patch.object(local_mod, "AcousticSegmenter", return_value=seg),
        patch.object(local_mod, "get_model", return_value=LoopOnceModel()),
    ):
        committed = asyncio.Event()

        async def on_message(booth_id, msg):
            await broadcast(booth_id, msg)
            if msg["status"] == "final":
                committed.set()

        task = asyncio.create_task(
            LocalProvider().run_stream(pipe, "en", "tiny", ProviderConfig(None), on_message, "b")
        )
        try:
            await asyncio.wait_for(committed.wait(), 2)
        finally:
            pipe.close()
            await asyncio.wait_for(task, 2)

    assert _finals(captions) == ["Clean bounded recovery."]
    # Commit ran directly (interim superseded) with temperature=0.0 then single 0.2 retry.
    assert [opt.get("temperature") for opt in recorded_options] == [0.0, 0.2]
    assert all(opt.get("beam_size") == 5 for opt in recorded_options)
    assert all(opt.get("best_of") == 1 for opt in recorded_options)


@pytest.mark.anyio
@pytest.mark.parametrize("tail_mode", ["silence", "eof", "short_silence_eof"])
async def test_soft_cut_then_64ms_noise_then_silence_or_eof_still_finalizes_for_translation(tail_mode: str) -> None:
    """A 64 ms (2-frame) noise onset after a soft cut must not clear pending finalization of the
    prior committed utterance: subsequent silence or EOF must finalize it and trigger translation."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import SILENCE_END_FRAMES, VAD_FRAME_BYTES, AcousticSegmenter

    # Soft cut: 22 speech frames + 5 micro-pause frames -> clean split (unfinalized utterance),
    # then 2 frames (64 ms) of brief noise, then silence or EOF.
    probs = [0.9] * 22 + [0.02] * 5 + [0.9] * 2
    if tail_mode == "silence":
        probs += [0.02] * SILENCE_END_FRAMES
    elif tail_mode == "short_silence_eof":
        probs += [0.02] * 3

    seg = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs),
        soft_max_speech_frames=20,
        micro_pause_frames=5,
        hard_max_speech_frames=60,
        silence_end_frames=SILENCE_END_FRAMES,
        pre_speech_pad_frames=0,
        interim_first_frames=0,
    )
    infer_calls = 0

    class PriorPhraseModel:
        def transcribe(self, audio, **kwargs):
            nonlocal infer_calls
            infer_calls += 1
            # No terminal punctuation so CaptionAggregator keeps it partial until natural pause/EOF.
            return [SimpleNamespace(text="Please review the draft", words=None, no_speech_prob=0.05)], None

    captions: list[dict] = []

    async def broadcast(booth_id, msg):
        if isinstance(msg, dict):
            captions.append(msg)

    translated_texts: list[str] = []

    async def fake_handle_translation(self, room_id, db_seg_id, text, booth_id, seg_id, seq):
        translated_texts.append(text)

    pipe = AudioPipe()
    pipe.write(b"\x00" * (len(probs) * VAD_FRAME_BYTES))
    pipe.close()

    with (
        patch.object(local_mod, "AcousticSegmenter", return_value=seg),
        patch.object(local_mod, "get_model", return_value=PriorPhraseModel()),
        patch(
            "portal.transcription.aggregator.CaptionAggregator._allocate_booth_sequence",
            new=AsyncMock(return_value=aggregator_module.CaptionAllocation(seq=1)),
        ),
        patch("portal.database.save_transcript_segment", new=AsyncMock(return_value=42)),
        patch("portal.translations.worker.TranslationWorker.handle_translation", new=fake_handle_translation),
    ):
        await LocalProvider().run_stream(pipe, "en", "tiny", ProviderConfig(None), broadcast, "ev-1-en", room_id=1)
        # Allow the tracked _save_and_translate background task to run.
        from portal import tasks as portal_tasks

        if portal_tasks._tasks:
            await asyncio.gather(*list(portal_tasks._tasks))

    assert infer_calls == 1
    assert _finals(captions) == ["Please review the draft"]
    assert translated_texts == ["Please review the draft"]


@pytest.mark.anyio
async def test_local_run_stream_clears_stale_interim_preview_when_formal_commit_is_empty() -> None:
    """When an onset preview was displayed and the formal commit transcribes as empty (e.g.
    filtered noise or low-confidence silence), a clear event must remove the stale preview."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import SILENCE_END_FRAMES, AcousticSegmenter

    probs = [0.9] * 35 + [0.02] * SILENCE_END_FRAMES
    seg = AcousticSegmenter(
        vad_fn=_make_vad_sequence(probs),
        interim_first_frames=20,
        interim_interval_frames=80,
        silence_end_frames=SILENCE_END_FRAMES,
        soft_max_speech_frames=80,
        hard_max_speech_frames=100,
    )

    class PreviewThenEmptyCommitModel:
        def transcribe(self, audio, **kwargs):
            if kwargs.get("beam_size") == 1:
                return [SimpleNamespace(text="Stale preview text", words=None, no_speech_prob=0.05)], None
            # Formal commit returns empty (filtered hallucination / silence).
            return [], None

    with (
        patch.object(local_mod, "AcousticSegmenter", return_value=seg),
        patch.object(local_mod, "get_model", return_value=PreviewThenEmptyCommitModel()),
    ):
        captions = await _capture_after_preview(len(probs), "Stale preview text")

    assert _finals(captions) == []
    statuses = [(c.get("status"), c.get("text")) for c in captions]
    assert ("partial", "Stale preview text") in statuses
    preview_idx = statuses.index(("partial", "Stale preview text"))
    assert ("clear", "") in statuses[preview_idx + 1 :]


@pytest.mark.anyio
async def test_local_run_stream_overlap_preserves_short_negation_continuous_no_no_and_short_distinct_words() -> None:
    """Forced-cut overlap deduplication strips ONLY confirmed same-utterance duplicates and never
    blindly truncates by timestamp, preserving short negations ('not'), continuous 'no no', and
    very short distinct words ('to', 'a', 'I') even when DTW shifts them inside the overlap cutoff."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter

    class TimedWord:
        def __init__(self, word: str, start: float, end: float) -> None:
            self.word, self.start, self.end = word, start, end

    async def run_forced_cut(chunk1_words, chunk2_words) -> list[str]:
        probs = [0.9] * 50  # hard cap at 35 frames (1.12s) -> forced cut + 15 frames on EOF
        seg = AcousticSegmenter(
            vad_fn=_make_vad_sequence(probs),
            soft_max_speech_frames=20,
            hard_max_speech_frames=35,
            pre_speech_pad_frames=0,
            interim_first_frames=0,
        )
        call_no = 0

        class OverlapTimedModel:
            def transcribe(self, audio, **kwargs):
                nonlocal call_no
                call_no += 1
                dur = len(audio) / 16000.0
                words = chunk1_words(dur) if call_no == 1 else chunk2_words(dur)
                return [_Segment(*words)], None

        captions: list[dict] = []

        async def broadcast(booth_id, msg):
            if isinstance(msg, dict):
                captions.append(msg)

        pipe = AudioPipe()
        pipe.write(b"\x00" * (len(probs) * VAD_FRAME_BYTES))
        pipe.close()
        with (
            patch.object(local_mod, "AcousticSegmenter", return_value=seg),
            patch.object(local_mod, "get_model", return_value=OverlapTimedModel()),
        ):
            await LocalProvider().run_stream(pipe, "en", "tiny", ProviderConfig(None), broadcast, "b")
        return _finals(captions)

    # 1) Short negation 'not' shifted left so its end (0.68s) <= old skip_seconds (0.69s): MUST be kept!
    finals_not = await run_forced_cut(
        lambda dur: [TimedWord(" Please", 0.05, 0.35), TimedWord(" do", dur - 0.70, dur - 0.35)],
        lambda dur: [
            TimedWord(" do", 0.28, 0.56),
            TimedWord(" not", 0.57, 0.68),
            TimedWord(" stop.", 0.72, 1.05),
        ],
    )
    assert finals_not == ["Please do not stop."]

    # 2) Continuous 'no no': 2nd 'no' shifted left so end (0.68s) <= old skip_seconds (0.69s): MUST be kept!
    finals_no_no = await run_forced_cut(
        lambda dur: [TimedWord(" Say", 0.05, 0.30), TimedWord(" no", dur - 0.65, dur - 0.35)],
        lambda dur: [
            TimedWord(" no", 0.30, 0.54),
            TimedWord(" no", 0.56, 0.68),
            TimedWord(" please.", 0.72, 1.05),
        ],
    )
    assert finals_no_no == ["Say no no please."]

    # 3) Very short distinct words ('to', 'a', and <20ms 'I') well inside overlap window: MUST all be kept!
    finals_short_distinct = await run_forced_cut(
        lambda dur: [TimedWord(" Go", dur - 0.65, dur - 0.35)],
        lambda dur: [
            TimedWord(" Go", 0.32, 0.53),
            TimedWord(" to", 0.54, 0.59),
            TimedWord(" a", 0.60, 0.64),
            TimedWord(" park.", 0.70, 1.05),
        ],
    )
    assert finals_short_distinct == ["Go to a park."]

    finals_ultra_short = await run_forced_cut(
        lambda dur: [TimedWord(" Now", dur - 0.65, dur - 0.35)],
        lambda dur: [
            TimedWord(" I", 0.58, 0.59),  # <20 ms distinct word inside previous span
            TimedWord(" see.", 0.65, 1.00),
        ],
    )
    assert finals_ultra_short == ["Now I see."]

    # 4) Clipped 0.0s overlap word ('going' -> 'ing') before confirmed 'to Seattle': strips garbage + dups.
    finals_clipped = await run_forced_cut(
        lambda dur: [
            TimedWord(" going", dur - 1.00, dur - 0.78),
            TimedWord(" to", dur - 0.77, dur - 0.55),
            TimedWord(" Seattle", dur - 0.54, dur - 0.26),
        ],
        lambda dur: [
            TimedWord(" ing", 0.00, 0.12),
            TimedWord(" to", 0.22, 0.44),
            TimedWord(" Seattle", 0.46, 0.74),
            TimedWord(" tomorrow.", 0.78, 1.15),
        ],
    )
    assert finals_clipped == ["going to Seattle tomorrow."]

    # 5) Garbled mid-word start ('pipelines' -> 'Highplines') before confirmed emitted word 'must':
    # strips garbled prefix + 'must' while keeping 'carefully.' untouched.
    finals_garbled = await run_forced_cut(
        lambda dur: [
            TimedWord(" audio", dur - 1.00, dur - 0.75),
            TimedWord(" pipelines", dur - 0.74, dur - 0.38),
            TimedWord(" must", dur - 0.37, dur - 0.22),
        ],
        lambda dur: [
            TimedWord(" Highplines", 0.00, 0.55),
            TimedWord(" must", 0.56, 0.78),
            TimedWord(" carefully.", 0.80, 1.15),
        ],
    )
    assert finals_garbled == ["audio pipelines must carefully."]


@pytest.mark.anyio
async def test_local_run_stream_propagates_vad_exception_and_cleans_up_on_cancel() -> None:
    """A VAD failure must propagate out of run_stream (so the outer worker can retry) without
    deadlocking inference, and cancelling run_stream must cancel both internal tasks cleanly."""
    from portal.transcription.providers import local as local_mod
    from portal.transcription.providers.local import VAD_FRAME_BYTES, AcousticSegmenter, _get_active_inferences

    # 1) VAD exception during push() propagates immediately (no deadlock waiting on inference_task).
    def failing_vad(_batch: bytes) -> list[float]:
        raise RuntimeError("silero vad onnx runtime error")

    seg_fail = AcousticSegmenter(vad_fn=failing_vad, interim_first_frames=0)
    pipe_fail = AudioPipe()
    pipe_fail.write(b"\x01" * (4 * VAD_FRAME_BYTES))
    # Intentionally leave pipe open to verify reader crash terminates inference without waiting for EOF.

    with patch.object(local_mod, "AcousticSegmenter", return_value=seg_fail):
        with pytest.raises(RuntimeError, match="silero vad onnx runtime error"):
            await asyncio.wait_for(
                LocalProvider().run_stream(pipe_fail, "en", "tiny", ProviderConfig(None), AsyncMock(), "b-vad-err"),
                timeout=2.0,
            )
    pipe_fail.close()
    assert _get_active_inferences() == 0

    # 2) External cancellation cleanly cancels both reader and inference tasks and restores active count.
    inference_started = asyncio.Event()

    def steady_speech_vad(batch: bytes) -> list[float]:
        return [0.9] * (len(batch) // VAD_FRAME_BYTES)

    seg_cancel = AcousticSegmenter(
        vad_fn=steady_speech_vad,
        silence_end_frames=13,
        soft_max_speech_frames=10,
        hard_max_speech_frames=12,
        interim_first_frames=0,
    )

    class BlockingProvider(LocalProvider):
        async def process_chunk(self, *args, **kwargs) -> str:
            inference_started.set()
            await asyncio.Event().wait()
            return ""

    pipe_cancel = AudioPipe()
    pipe_cancel.write(b"\x02" * (14 * VAD_FRAME_BYTES))

    with patch.object(local_mod, "AcousticSegmenter", return_value=seg_cancel):
        run_task = asyncio.create_task(
            BlockingProvider().run_stream(pipe_cancel, "en", "tiny", ProviderConfig(None), AsyncMock(), "b-cancel")
        )
        await asyncio.wait_for(inference_started.wait(), timeout=2.0)
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_task, timeout=2.0)

    pipe_cancel.close()
    assert _get_active_inferences() == 0


def test_preview_budget_spans_pauses_without_delaying_commits() -> None:
    turn = [0.9] * 40 + [0.02] * 13
    probs = turn * 2 + [0.02] * 150 + turn
    segmenter = local_provider.AcousticSegmenter(vad_fn=_make_vad_sequence(probs))
    pcm = bytes(len(probs) * local_provider.VAD_FRAME_BYTES)
    events = segmenter.push(pcm)
    assert [event.is_interim for event in events] == [True, False, False, True, False]
    assert all(event.is_natural_pause for event in events if not event.is_interim)
    assert segmenter.flush() == []


@pytest.mark.anyio
@pytest.mark.parametrize("language", ["zh", "zh-TW", "ZH_hant"])
async def test_chinese_stream_keeps_context_and_commits_short_turns(language: str) -> None:
    # The second turn crosses the default ceiling without a pause. No extra decode or
    # overlap should separate the two halves. The final short command ends at EOF.
    probs = [0.9] * 7 + [0.01] * 13 + [0.9] * 140 + [0.01] * 13 + [0.9] * 7
    pipe = AudioPipe()
    pipe.write(bytes(len(probs) * local_provider.VAD_FRAME_BYTES))
    pipe.close()
    provider = LocalProvider()
    config = ProviderConfig(None, vocabulary=SpeechVocabulary(spellings=("VoxBento",)))
    broadcast = AsyncMock()
    with (
        patch.object(local_provider, "SileroStreamVAD", return_value=_make_vad_sequence(probs)),
        patch.object(
            provider, "process_chunk", new=AsyncMock(side_effect=["等等", "不要關閉 voxbento", "不行"])
        ) as decode,
    ):
        await provider.run_stream(pipe, language, "base", config, broadcast, "demo")
    assert _finals([call.args[1] for call in broadcast.await_args_list]) == ["等等", "不要關閉 VoxBento", "不行"]
    assert decode.await_count == 3
    assert all(call.args[1] == "zh" and not call.kwargs["trim_right_edge_seconds"] for call in decode.await_args_list)


@pytest.mark.parametrize(
    ("previous", "prefix", "anchor"),
    [("can", "not", "stop"), ("cannot", "not", "go"), ("先", "不", "要"), ("等", "等", "我")],
)
def test_later_overlap_match_cannot_erase_unverified_prefix(previous: str, prefix: str, anchor: str) -> None:
    tail = [
        local_provider._TimedAlignmentUnit(previous, 0.15, 0.30),
        local_provider._TimedAlignmentUnit(anchor, 0.32, 0.55),
    ]
    words = [
        SimpleNamespace(word=prefix, start=0.0, end=0.16),
        SimpleNamespace(word=anchor, start=0.32, end=0.55),
    ]
    assert local_provider._strip_overlap_boundary_duplicates(tail, words, 1.0) == [prefix, anchor]


@pytest.mark.parametrize(("previous", "prefix"), [("schedule", "scheduled"), ("download", "load")])
def test_clipped_or_extended_stem_needs_two_timed_matches(previous: str, prefix: str) -> None:
    tail = [
        local_provider._TimedAlignmentUnit(previous, 0.0, 0.20),
        local_provider._TimedAlignmentUnit("the", 0.20, 0.40),
        local_provider._TimedAlignmentUnit("update", 0.40, 0.72),
    ]
    words = [
        SimpleNamespace(word=prefix, start=0.0, end=0.20),
        SimpleNamespace(word=" the", start=0.20, end=0.40),
        SimpleNamespace(word=" update", start=0.40, end=0.72),
        SimpleNamespace(word=" now", start=0.72, end=0.95),
    ]
    strip = local_provider._strip_overlap_boundary_duplicates
    assert strip(tail, words[:2], 1.0) == [prefix, " the"]
    assert strip(tail, words, 1.0) == [" now"]
    words[2].start, words[2].end = 0.75, 0.92
    assert strip(tail, words, 1.0) == [word.word for word in words]


def test_local_real_vad_batch_matches_sequential_frames() -> None:
    frames = np.random.default_rng(7).integers(-3000, 3000, 1024, dtype=np.int16).tobytes()
    batch = local_provider.SileroStreamVAD()(frames)
    vad = local_provider.SileroStreamVAD()
    split = local_provider.VAD_FRAME_BYTES
    sequential = vad(frames[:split]) + vad(frames[split:])
    assert len(batch) == 2
    assert batch == pytest.approx(sequential, abs=1e-6)


def scripted_segments(*batches):
    return SimpleNamespace(push=MagicMock(side_effect=batches), flush=lambda: [])


@pytest.mark.anyio
async def test_local_failed_pause_finalizes_only_settled_text() -> None:
    probs = [0.9] * 103 + [0.01] * 13
    pipe = AudioPipe()
    pipe.write(bytes(len(probs) * local_provider.VAD_FRAME_BYTES))
    pipe.close()
    provider = LocalProvider()
    cb = AsyncMock()
    with (
        patch.object(local_provider, "SileroStreamVAD", return_value=_make_vad_sequence(probs)),
        patch.object(provider, "process_chunk", side_effect=["Do not", RuntimeError("lost tail")]) as decode,
    ):
        await provider.run_stream(pipe, "en", "base", ProviderConfig(None), cb, "b")
    assert decode.await_count == 2
    assert [(c.args[1]["status"], c.args[1]["text"]) for c in cb.await_args_list] == [
        ("partial", "Do not"),
        ("final", "Do not"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [False, True])
async def test_local_reader_drains_commits_before_exit(failure: bool) -> None:
    error = OSError("broken pipe")
    pipe = AudioPipe()
    pipe.stdout.read = AsyncMock(side_effect=[bytes(20 * local_provider.VAD_FRAME_BYTES), error if failure else b""])
    cb = AsyncMock()

    async def decode(*args, **kwargs):
        await asyncio.sleep(0)
        return "verified"

    with (
        patch.object(local_provider, "SileroStreamVAD", return_value=_make_vad_sequence([0.9] * 7 + [0.01] * 13)),
        patch.object(LocalProvider, "process_chunk", decode),
    ):
        run = LocalProvider().run_stream(pipe, "en", "base", ProviderConfig(None), cb, "b")
        if failure:
            with pytest.raises(OSError) as raised:
                await run
            assert raised.value is error
        else:
            await run
    assert _finals([c.args[1] for c in cb.await_args_list]) == ["verified"]


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["push", "flush"])
@pytest.mark.parametrize("queued", [False, True])
async def test_local_vad_failure_drains_accepted_work(failure: str, queued: bool) -> None:
    error = RuntimeError("vad")
    shown = asyncio.Event()
    messages = []
    S = local_provider.SpeechSegment
    first = S(b"first", False, is_clean_boundary=False)
    seg = scripted_segments([first], [S(b"second", False)], error) if queued else scripted_segments([first], error)
    seg.flush = MagicMock(side_effect=error)
    reads = iter([b"first", *([b"second"] if queued else []), b"bad" if failure == "push" else b""])

    async def read(_size):
        raw = next(reads)
        if raw != b"first":
            await shown.wait()
        return raw

    async def broadcast(_, msg):
        messages.append(msg)
        shown.set()

    async def decode(audio, *args, **kwargs):
        if audio == b"second":
            # Allow the reader to terminate while the queued commit is still decoding.
            await asyncio.sleep(0.01)
        return audio.decode()

    pipe = SimpleNamespace(stdout=SimpleNamespace(read=read))
    with (
        patch.object(local_provider, "AcousticSegmenter", return_value=seg),
        patch.object(LocalProvider, "process_chunk", side_effect=decode),
        pytest.raises(RuntimeError) as caught,
    ):
        await asyncio.wait_for(LocalProvider().run_stream(pipe, "en", "base", ProviderConfig(None), broadcast, "b"), 2)
    assert caught.value is error
    assert seg.flush.call_count == int(failure == "flush")
    assert _finals(messages) == ["first second" if queued else "first"]
    assert messages[-1]["status"] == "final"


@pytest.mark.anyio
async def test_local_preserves_first_reader_error_during_drain() -> None:
    original = OSError("input")
    pipe = SimpleNamespace(stdout=SimpleNamespace(read=AsyncMock(side_effect=[b"audio", original])))
    seg = scripted_segments([local_provider.SpeechSegment(b"audio", True)])
    seg.flush = MagicMock(side_effect=RuntimeError("flush"))
    with (
        patch.object(local_provider, "AcousticSegmenter", return_value=seg),
        patch.object(LocalProvider, "process_chunk", side_effect=TypeError("secondary")) as decode,
        pytest.raises(OSError) as caught,
    ):
        await asyncio.wait_for(
            LocalProvider().run_stream(pipe, "en", "base", ProviderConfig(None), AsyncMock(), "b"), 2
        )
    assert caught.value is original
    decode.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("block", ["clear", "partial", "final", "after_final", "timeout"])
async def test_local_cancel_during_preview_replacement(block: str) -> None:
    pipe = AudioPipe()
    shown = asyncio.Event()
    blocked = asyncio.Event()
    attempts = []
    delivered = []
    S = local_provider.SpeechSegment
    commit = S(b"" if block in {"clear", "timeout"} else b"yy", True)
    seg = scripted_segments([S(b"xx", False, is_interim=True)], [commit])
    accepted = "These are five accepted words." if block in {"final", "after_final"} else "accepted"

    async def broadcast(_, msg):
        attempts.append(msg)
        if len(attempts) == (3 if block == "after_final" else 2) or (block == "timeout" and len(attempts) > 2):
            blocked.set()
            await asyncio.Future()
        delivered.append(msg)
        shown.set()

    before = asyncio.all_tasks()
    with (
        patch.object(local_provider, "AcousticSegmenter", return_value=seg),
        patch.object(LocalProvider, "process_chunk", side_effect=["unverified", accepted]),
        patch.object(
            CaptionAggregator, "_allocate_booth_sequence", return_value=aggregator_module.CaptionAllocation(seq=1)
        ) as allocate,
        patch("portal.database.save_transcript_segment", return_value=None) as save,
    ):
        task = asyncio.create_task(
            LocalProvider().run_stream(pipe, "en", "base", ProviderConfig(None), broadcast, "b", 1)
        )
        pipe.write(b"xx")
        await asyncio.wait_for(shown.wait(), 2)
        pipe.write(b"yy")
        await asyncio.wait_for(blocked.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    interrupted = ["final", "clear"] if block == "after_final" else ["clear" if block == "timeout" else block]
    assert [m["status"] for m in attempts] == ["partial", *interrupted, "clear"]
    assert attempts[0]["preview_id"] == attempts[-1]["preview_id"]
    assert _finals(delivered) == ([accepted] if block == "after_final" else [])
    assert delivered[-1]["status"] == ("partial" if block == "timeout" else "clear")
    assert allocate.await_count == int(block in {"final", "after_final"})
    assert save.await_count == int(block == "after_final")
    assert not (asyncio.all_tasks() - before)


@pytest.mark.anyio
async def test_local_echo_cannot_erase_later_confident_word() -> None:
    pipe = AudioPipe()
    pipe.write(bytes(110 * local_provider.VAD_FRAME_BYTES))
    pipe.close()
    cb = AsyncMock()
    model = MagicMock()

    def utterance(start, prob):
        word = SimpleNamespace(word="Bento", start=start, end=start + 0.2)
        return [SimpleNamespace(words=[word], no_speech_prob=prob)], None

    model.transcribe.side_effect = [utterance(2.3, 0.45), utterance(0.228, 0.01)]
    with (
        patch.object(local_provider, "SileroStreamVAD", return_value=_make_vad_sequence([0.9] * 110)),
        patch.object(local_provider, "get_model", return_value=model),
    ):
        await LocalProvider().run_stream(pipe, "en", "base", ProviderConfig(None, prompt="Bento"), cb, "b")
    assert _finals([c.args[1] for c in cb.await_args_list]) == ["Bento"]


def test_local_rejected_echo_does_not_consume_overlap_anchor() -> None:
    def segment(text, prob):
        words = [SimpleNamespace(word=w, start=i * 0.3, end=i * 0.3 + 0.2) for i, w in enumerate(text)]
        return SimpleNamespace(words=words, no_speech_prob=prob)

    state = local_provider._StreamOverlapState(
        overlap_audio_seconds=1.0, emitted_tail_units=[local_provider._TimedAlignmentUnit("go", 0, 0.2)]
    )
    model = MagicMock()
    model.transcribe.return_value = ([segment(["go", " name"], 0.45), segment(["go", " now"], 0.01)], None)
    with patch.object(local_provider, "get_model", return_value=model):
        text = LocalProvider()._run_inference(
            np.zeros(32000), "en", "base", None, prompt="name", pre_segmented=True, overlap_state=state
        )
    assert text == "now"
    assert state.emitted_words == [(" now", 0.3, 0.5)]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["cancel", "failed", "overload"])
async def test_local_discard_stale_preview(mode: str) -> None:
    preview = local_provider.SpeechSegment(b"xx", False, is_interim=True)
    commit = local_provider.SpeechSegment(b"xx", True)
    batch = [commit] * (8 if mode == "overload" else 1)
    pipe = AudioPipe()
    cb = AsyncMock()
    shown = asyncio.Event()

    async def broadcast(booth, msg):
        await cb(booth, msg)
        shown.set()

    with (
        patch.object(local_provider, "AcousticSegmenter", return_value=scripted_segments([preview], batch)),
        patch.object(LocalProvider, "process_chunk", side_effect=["unverified", RuntimeError("decode")]),
    ):
        task = asyncio.create_task(LocalProvider().run_stream(pipe, "en", "base", ProviderConfig(None), broadcast, "b"))
        pipe.write(b"xx")
        await asyncio.wait_for(shown.wait(), 2)
        if mode == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            pipe.write(b"yy")
            pipe.close()
            await asyncio.wait_for(task, 2)
    msgs = [call.args[1] for call in cb.await_args_list]
    assert [m["status"] for m in msgs if isinstance(m, dict)] == ["partial", "clear"]
    assert msgs[0]["segment_id"] and msgs[0]["preview_id"] == msgs[1]["preview_id"]
    if mode == "overload":
        assert "overloaded" in msgs[-1]


@pytest.mark.anyio
async def test_local_preview_wire_contract_on_vad_failure() -> None:
    """The listener socket test consumes the same two messages, with just the random IDs normalized."""
    shown = asyncio.Event()
    wire = []
    socket = AsyncMock()

    async def send(payload):
        wire.append(json.loads(payload))
        shown.set()

    socket.send_text.side_effect = send
    error = RuntimeError("vad")
    seg = scripted_segments([local_provider.SpeechSegment(b"xx", False, is_interim=True)], error)
    pipe = AudioPipe()
    listener_manager.add(socket, "preview-test")
    try:
        with (
            patch.object(local_provider, "AcousticSegmenter", return_value=seg),
            patch.object(LocalProvider, "process_chunk", return_value="unverified"),
        ):
            task = asyncio.create_task(
                LocalProvider().run_stream(
                    pipe, "en", "base", ProviderConfig(None), broadcast_transcription, "preview-test"
                )
            )
            pipe.write(b"xx")
            await asyncio.wait_for(shown.wait(), 2)
            pipe.write(b"yy")
            with pytest.raises(RuntimeError) as caught:
                await asyncio.wait_for(task, 2)
    finally:
        listener_manager.remove(socket, "preview-test")
    assert caught.value is error
    assert wire[0]["segment_id"] and wire[0]["preview_id"] == wire[1]["preview_id"]
    wire[0]["segment_id"] = "new"
    wire[0]["preview_id"] = wire[1]["preview_id"] = "p1"
    assert wire == json.loads(Path(__file__).with_name("local_preview.json").read_text(encoding="utf-8"))


@pytest.mark.anyio
async def test_local_evicted_pause_separates_verified_turns() -> None:
    pipe = AudioPipe()
    cb = AsyncMock()
    settled = asyncio.Event()

    async def broadcast(booth, msg):
        await cb(booth, msg)
        settled.set()

    S = local_provider.SpeechSegment
    with (
        patch.object(
            local_provider,
            "AcousticSegmenter",
            return_value=scripted_segments([S(b"xx", False)], [S(b"", True), S(b"xx", True)]),
        ),
        patch.object(local_provider, "STREAM_QUEUE_MAXSIZE", 1),
        patch.object(LocalProvider, "process_chunk", side_effect=["before", "after"]),
    ):
        task = asyncio.create_task(LocalProvider().run_stream(pipe, "en", "base", ProviderConfig(None), broadcast, "b"))
        pipe.write(b"xx")
        await asyncio.wait_for(settled.wait(), 2)
        pipe.write(b"yy")
        pipe.close()
        await asyncio.wait_for(task, 2)
    assert _finals([c.args[1] for c in cb.await_args_list]) == ["before", "after"]


@pytest.mark.anyio
@pytest.mark.parametrize("direct", [False, True])
async def test_local_running_thread_blocks_other_preview_after_cancel(direct: bool) -> None:
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def blocked(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return "late"

    pipe = AudioPipe()
    pipe.write(b"xx")
    provider = LocalProvider()
    S = local_provider.SpeechSegment
    with (
        patch.object(local_provider, "AcousticSegmenter", return_value=scripted_segments([S(b"xx", True)])),
        patch.object(provider, "_run_inference", side_effect=blocked),
    ):
        task = asyncio.create_task(
            provider.process_chunk(b"xx", "en", "base", ProviderConfig(None))
            if direct
            else provider.run_stream(pipe, "en", "base", ProviderConfig(None), AsyncMock(), "b")
        )
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            count = local_provider._get_active_inferences()
            other = AudioPipe()
            other.write(b"xx")
            attempted = asyncio.Event()

            async def read(n):
                if attempted.is_set():
                    await asyncio.sleep(0)
                    return b""
                attempted.set()
                return b"xx"

            other.stdout.read = read
            with (
                patch.object(
                    local_provider,
                    "AcousticSegmenter",
                    return_value=scripted_segments([S(b"xx", False, is_interim=True)]),
                ),
                patch.object(LocalProvider, "process_chunk", return_value="preview") as preview,
            ):
                await LocalProvider().run_stream(other, "en", "base", ProviderConfig(None), AsyncMock(), "other")
            preview.assert_not_called()
            assert count == 1
        finally:
            release.set()
            pipe.close()
            async with asyncio.timeout(2):
                while local_provider._get_active_inferences():
                    await asyncio.sleep(0.005)
    assert local_provider._get_active_inferences() == 0


@pytest.mark.anyio
async def test_local_queued_cancellation_does_not_leak_capacity() -> None:
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        occupied = pool.submit(release.wait, 5)
        try:
            provider = LocalProvider()
            with (
                patch.object(loop, "run_in_executor", side_effect=lambda _, fn: submit(pool, fn)),
                patch.object(provider, "_run_inference") as infer,
            ):
                task = asyncio.create_task(provider.process_chunk(b"xx", "en", "base", ProviderConfig(None)))
                await asyncio.sleep(0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await asyncio.sleep(0)
        finally:
            release.set()
            occupied.result(timeout=2)
    infer.assert_not_called()
    assert local_provider._get_active_inferences() == 0


@pytest.mark.anyio
async def test_local_failed_commit_resets_overlap_before_next_decode() -> None:
    S = local_provider.SpeechSegment
    pipe = AudioPipe()
    pipe.write(b"xx")
    pipe.close()
    cb = AsyncMock()
    sizes = []

    def decode(audio, *args, **kwargs):
        sizes.append(audio.size)
        state = kwargs["overlap_state"]
        if len(sizes) == 1:
            state.emitted_words = [("before", 0.1, 0.5)]
            state.last_word_end = 0.5
            return "before"
        if len(sizes) == 2:
            raise RuntimeError("failed")
        assert not state.emitted_tail_units and not state.skip_seconds
        return "after"

    provider = LocalProvider()
    with (
        patch.object(
            local_provider,
            "AcousticSegmenter",
            return_value=scripted_segments(
                [S(bytes(32000), False, False), S(bytes(32000), False, False), S(bytes(16000), True)]
            ),
        ),
        patch.object(provider, "_run_inference", side_effect=decode),
    ):
        await provider.run_stream(pipe, "en", "base", ProviderConfig(None), cb, "b")
    assert sizes == [16000, 32000, 8000]
    assert _finals([c.args[1] for c in cb.await_args_list]) == ["before", "after"]
    assert local_provider._get_active_inferences() == 0


@pytest.mark.anyio
@pytest.mark.parametrize("release", ["open", "eof", "eof_only"])
async def test_local_inflight_preview_yields_to_queued_commit(release: str) -> None:
    pipe = AudioPipe()
    cb = AsyncMock()
    started = asyncio.Event()
    queued = asyncio.Event()
    committing = asyncio.Event()
    S = local_provider.SpeechSegment
    seg = scripted_segments([S(b"xx", False, is_interim=True)], [S(b"yy", True)])
    reads = iter([b"xx", b"yy"])

    async def read(_size):
        if raw := next(reads, None):
            if raw == b"yy":
                await started.wait()
                if release == "eof_only":
                    return b""
            return raw
        # The next read proves the commit has been enqueued. Keep EOF out of
        # the open-reader case until inference actually starts that commit.
        if release == "open":
            queued.set()
            await committing.wait()
        return b""

    pipe.stdout.read = read

    async def decode(audio, *args, **kwargs):
        if kwargs.get("interim"):
            started.set()
            await queued.wait()
            return "obsolete"
        committing.set()
        return "verified"

    def flush():
        queued.set()
        return []

    seg.flush = flush
    with (
        patch.object(local_provider, "AcousticSegmenter", return_value=seg),
        patch.object(LocalProvider, "process_chunk", side_effect=decode),
    ):
        await asyncio.wait_for(LocalProvider().run_stream(pipe, "en", "base", ProviderConfig(None), cb, "b"), 2)
    messages = [c.args[1] for c in cb.await_args_list]
    assert _finals(messages) == ([] if release == "eof_only" else ["verified"])
    assert all(m["text"] != "obsolete" for m in messages)


@pytest.mark.anyio
async def test_local_unexpected_decode_error_is_not_swallowed() -> None:
    pipe = AudioPipe()
    pipe.write(b"xx")
    pipe.close()
    cb = AsyncMock()
    S = local_provider.SpeechSegment
    with (
        patch.object(
            local_provider, "AcousticSegmenter", return_value=scripted_segments([S(b"xx", False), S(b"yy", True)])
        ),
        patch.object(LocalProvider, "process_chunk", side_effect=["verified", TypeError("bug")]),
    ):
        with pytest.raises(TypeError, match="bug"):
            await LocalProvider().run_stream(pipe, "en", "base", ProviderConfig(None), cb, "b")
    assert _finals([c.args[1] for c in cb.await_args_list]) == ["verified"]
