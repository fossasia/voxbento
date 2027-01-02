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
from portal.transcription.providers.base import ProviderConfig, TranscriptionProvider, pcm_to_wav
from portal.transcription.providers.local import LocalProvider
from portal.transcription.providers.nvidia import NVIDIAProvider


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
