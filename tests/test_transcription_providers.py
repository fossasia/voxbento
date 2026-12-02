from __future__ import annotations

import asyncio
import base64
import gc
import json
import logging
import sys
import threading
import time
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import numpy as np
import pytest
import websockets

import portal.globals as pg
from portal.live_demo import AudioPipe
from portal.transcription import aggregator as aggregator_module
from portal.transcription.aggregator import CaptionAggregator
from portal.transcription.providers import elevenlabs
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

    async def test_openai_process_chunk_returns_empty_on_api_error(self):
        from portal.transcription.providers.openai import OpenAIProvider

        provider = OpenAIProvider()
        config = ProviderConfig(api_key="fake")

        mock_client = MagicMock()
        mock_client.is_closed = False
        mock_client.post = AsyncMock(side_effect=httpx.ConnectError("Connection error"))

        pg.shared_http_client = mock_client

        try:
            with pytest.raises(Exception):
                await provider.process_chunk(b"\x00" * 3200, "en", "whisper-1", config)
        finally:
            pg.shared_http_client = None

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
async def test_chunks_still_queued_when_the_audio_ends_are_transcribed():
    """The last seconds before the stream ends reach the captions instead of being dropped."""
    from portal.transcription.providers.base import BoothTranscriptionState

    class SlowProvider(TranscriptionProvider):
        async def process_chunk(self, chunk, language_code, model_variant, config, booth_state=None):
            await asyncio.sleep(0.05)  # slower than the reader, so chunks wait in the queue
            return f"words {len(chunk)}."

    class EndedProcess:
        def __init__(self, data: bytes) -> None:
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data(data)
            self.stdout.feed_eof()
            self.returncode = None

    captions = []

    async def broadcast(booth_id, message):
        if isinstance(message, dict) and message.get("status") in ("partial", "final"):
            captions.append(message["text"])

    three_seconds = 16000 * 2 * 3
    process = EndedProcess(b"\0" * (three_seconds * 2 + 1000))
    await SlowProvider().run_stream(process, "en", "m", ProviderConfig(None), broadcast, "b")
    assert any("words 1000." in text for text in captions), captions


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
async def test_stopping_nvidia_does_not_wait_for_a_stalled_listener(monkeypatch):
    """A caption stuck on a listener that stopped reading must not hold the booth's stop up."""
    client = _riva(bytearray(), [])

    def streaming_response_generator(self, audio_chunks, streaming_config):
        alternative = SimpleNamespace(transcript="first.")
        yield SimpleNamespace(results=[SimpleNamespace(alternatives=[alternative], is_final=True)])
        for _ in audio_chunks:
            pass

    monkeypatch.setattr(client.ASRService, "streaming_response_generator", streaming_response_generator)
    monkeypatch.setitem(sys.modules, "riva", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "riva.client", client)
    monkeypatch.setattr("portal.config.settings.nvidia_function_id", "fn")
    sending = asyncio.Event()

    async def broadcast(booth_id, message):
        sending.set()
        await asyncio.Event().wait()  # never delivered

    pipe = AudioPipe()
    pipe.write(b"\0" * 4096 * 20)
    run = asyncio.create_task(
        NVIDIAProvider().run_stream(pipe, "en", "parakeet", ProviderConfig(api_key="nvapi-x"), broadcast, "b", None)
    )
    try:
        await asyncio.wait_for(sending.wait(), 5)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 2)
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


class _FakeStdout:
    def __init__(self, items: list[bytes | float]):
        # Bytes items are returned directly; float items sleep before returning b"" or next chunk.
        self._items = list(items)
        self._idx = 0

    async def read(self, _n: int = 4096) -> bytes:
        while self._idx < len(self._items):
            item = self._items[self._idx]
            self._idx += 1
            if isinstance(item, float):
                await asyncio.sleep(item)
                continue
            return item
        return b""


class _FakeProcess:
    def __init__(self, stdout_items: list[bytes | float]):
        self.returncode = None
        self.stdout = _FakeStdout(stdout_items)


class _FakeSarvamWebSocket:
    def __init__(
        self,
        server_messages: list[dict] | None = None,
        *,
        close_on_end: bool = True,
        auto_close: bool = False,
        end_messages: list[dict] | None = None,
        closed: bool = False,
        receive_error: BaseException | None = None,
    ):
        self.sent: list[dict] = []
        self._incoming: asyncio.Queue[str | BaseException | None] = asyncio.Queue()
        self._close_on_end = close_on_end
        self._end_messages = list(end_messages or [])
        self.closed = closed
        for msg in server_messages or []:
            self._incoming.put_nowait(json.dumps(msg))
        if receive_error is not None:
            self._incoming.put_nowait(receive_error)
        if auto_close:
            self._incoming.put_nowait(None)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def send(self, raw: str) -> None:
        payload = json.loads(raw)
        self.sent.append(payload)
        # In GA protocol, EOF is signaled with {"type": "flush"}
        if payload.get("type") == "flush" or payload.get("event") == "end":
            for msg in self._end_messages:
                await self._incoming.put(json.dumps(msg))
            if self._close_on_end or self._end_messages:
                await self._incoming.put(None)

    def push_server_event(self, payload: dict) -> None:
        self._incoming.put_nowait(json.dumps(payload))

    def close_server_stream(self) -> None:
        self._incoming.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.mark.anyio
class TestSarvamProvider:
    async def test_sarvam_registered_in_worker_providers(self):
        from portal.transcription.constants import ALLOWED_MODELS, ProviderEnum
        from portal.transcription.providers.sarvam import SarvamProvider
        from portal.transcription.worker import PROVIDERS

        assert isinstance(PROVIDERS.get("sarvam"), SarvamProvider)
        assert ProviderEnum.SARVAM.value == "sarvam"
        assert ALLOWED_MODELS[ProviderEnum.SARVAM] == {"saaras:v3"}

    async def test_sarvam_process_chunk_raises_not_implemented(self):
        from portal.transcription.providers.sarvam import SarvamProvider

        with pytest.raises(NotImplementedError, match="streaming-only"):
            await SarvamProvider().process_chunk(
                b"\x00\x00",
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
            )

    async def test_sarvam_get_api_key_decrypts_event_key(self):
        from portal.crypto import encrypt_val
        from portal.models import Event
        from portal.transcription.constants import ProviderEnum
        from portal.transcription.providers.base import get_api_key

        event_empty = Event(slug="evt-empty", display_name="Empty")
        assert get_api_key(event_empty, ProviderEnum.SARVAM) is None

        with patch("portal.config.settings.api_key_encryption_key", "test-key-encryption-key-for-sarvam-get-key"):
            import portal.crypto as crypto_mod

            crypto_mod._fernet = None
            try:
                event_with_key = Event(
                    slug="evt-sarvam",
                    display_name="Sarvam",
                    encrypted_sarvam_api_key=encrypt_val("sarvam-secret-123"),
                )
                assert get_api_key(event_with_key, ProviderEnum.SARVAM) == "sarvam-secret-123"

                event_padded = Event(
                    slug="evt-sarvam-padded",
                    display_name="Sarvam Padded",
                    encrypted_sarvam_api_key=encrypt_val("  sarvam-padded-456  "),
                )
                assert get_api_key(event_padded, ProviderEnum.SARVAM) == "sarvam-padded-456"

                event_whitespace = Event(
                    slug="evt-sarvam-ws",
                    display_name="Sarvam Whitespace",
                    encrypted_sarvam_api_key=encrypt_val("   \t\n  "),
                )
                assert get_api_key(event_whitespace, ProviderEnum.SARVAM) is None
            finally:
                crypto_mod._fernet = None

    @pytest.mark.parametrize(
        ("raw_code", "expected"),
        [
            ("", "unknown"),
            ("   ", "unknown"),
            (None, "unknown"),
            ("floor", "unknown"),
            ("auto", "unknown"),
            ("unknown", "unknown"),
            ("or", "od-IN"),
            ("or-IN", "od-IN"),
            ("or-in", "od-IN"),
            ("od", "od-IN"),
            ("od-IN", "od-IN"),
            ("hi", "hi-IN"),
            ("hi-IN", "hi-IN"),
            ("en", "en-IN"),
            ("en-IN", "en-IN"),
            ("kok-IN", "kok-IN"),
        ],
    )
    async def test_sarvam_language_mapping(self, raw_code, expected):
        from portal.transcription.providers.sarvam import is_supported_sarvam_language, map_sarvam_language_code

        assert map_sarvam_language_code(raw_code) == expected
        assert is_supported_sarvam_language(raw_code) is True

    @pytest.mark.parametrize("unsupported_code", ["fr", "es", "de", "en-US", "xx", "zh-CN"])
    async def test_sarvam_unsupported_language_rejected(self, unsupported_code):
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import (
            SarvamProvider,
            is_supported_sarvam_language,
            map_sarvam_language_code,
        )

        assert is_supported_sarvam_language(unsupported_code) is False
        with pytest.raises(ValueError, match="Unsupported Sarvam language code"):
            map_sarvam_language_code(unsupported_code)

        with patch("websockets.connect") as mock_connect:
            with pytest.raises(FatalTranscriptionError, match="Unsupported Sarvam language code"):
                await SarvamProvider().run_stream(
                    _FakeProcess([b"\x01\x02"]),
                    unsupported_code,
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "evt-1-bad-lang",
                )
        mock_connect.assert_not_called()

    @pytest.mark.parametrize("api_key", [None, "", "   ", "\t\n"])
    async def test_sarvam_missing_api_key_does_not_connect(self, api_key):
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        provider = SarvamProvider()
        process = _FakeProcess([b"\x01\x02"])
        broadcast = AsyncMock()

        with patch("websockets.connect") as mock_connect:
            with pytest.raises(FatalTranscriptionError, match="Sarvam API key missing"):
                await provider.run_stream(
                    process, "hi-IN", "saaras:v3", ProviderConfig(api_key=api_key), broadcast, "evt-1-hi"
                )

        mock_connect.assert_not_called()
        broadcast.assert_not_awaited()

    async def test_sarvam_connects_with_ga_websocket_request_format_and_handshake(self):
        from portal.transcription.providers.sarvam import SarvamProvider

        pcm_chunk = b"\x01\x02\x03\x04" * 100
        ws = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "events", "data": {"signal_type": "START_SPEECH"}},
                {"type": "data", "data": {"transcript": "नमस्ते दुनिया", "request_id": "req-123"}},
                {"type": "events", "data": {"signal_type": "END_SPEECH"}},
            ],
            close_on_end=True,
        )
        process = _FakeProcess([pcm_chunk])
        broadcasts: list[tuple[str, object]] = []

        async def broadcast(booth_id, payload):
            broadcasts.append((booth_id, payload))

        connect_mock = MagicMock(return_value=ws)
        with patch("websockets.connect", connect_mock):
            await SarvamProvider().run_stream(
                process, "or", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), broadcast, "evt-1-or"
            )

        connect_mock.assert_called_once()
        called_url = connect_mock.call_args.args[0]
        called_headers = connect_mock.call_args.kwargs["additional_headers"]
        parsed = urlparse(called_url)
        query = parse_qs(parsed.query)

        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "wss://api.sarvam.ai/speech-to-text/ws"
        assert called_headers == {"Api-Subscription-Key": "sarvam-secret"}
        assert query == {
            "language-code": ["od-IN"],
            "model": ["saaras:v3"],
            "mode": ["transcribe"],
            "sample_rate": ["16000"],
            "flush_signal": ["true"],
        }

        # Check audio frame payload conforms to GA schema
        assert len(ws.sent) >= 2
        assert ws.sent[0] == {
            "audio": {
                "data": base64.b64encode(pcm_chunk).decode("utf-8"),
                "sample_rate": "16000",
                "encoding": "audio/wav",
            }
        }
        # Final EOF sent as flush
        assert ws.sent[-1] == {"type": "flush"}

        # Captions must be final-per-utterance; no partial captions emitted
        partial_msgs = [p for _, p in broadcasts if isinstance(p, dict) and p.get("status") == "partial"]
        final_msgs = [p for _, p in broadcasts if isinstance(p, dict) and p.get("status") == "final"]
        assert len(partial_msgs) == 0
        assert len(final_msgs) == 1
        assert final_msgs[0]["text"] == "नमस्ते दुनिया"

    async def test_sarvam_reconnect_refreshes_api_key_when_credentials_rotate(self):
        """Regression test: verify rotated API key is used on reconnect when credentials change."""
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        current_key = "initial-api-key"

        class DynamicConfig(ProviderConfig):
            def get_key(self) -> str | None:
                return current_key

        good_ws = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "Transcript with rotated key"}},
            ],
            close_on_end=True,
        )
        process = _FakeProcess([b"\x01\x02"])
        broadcasts: list[dict] = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        attempt_count = 0

        def connect_hook(url, **kwargs):
            nonlocal attempt_count, current_key
            attempt_count += 1
            if attempt_count == 1:
                assert kwargs["additional_headers"] == {"Api-Subscription-Key": "initial-api-key"}
                # Rotate key while first attempt fails
                current_key = "rotated-api-key-999"
                raise OSError("connection drop triggering reconnect")
            assert kwargs["additional_headers"] == {"Api-Subscription-Key": "rotated-api-key-999"}
            return good_ws

        connect_mock = MagicMock(side_effect=connect_hook)
        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                process,
                "hi-IN",
                "saaras:v3",
                DynamicConfig(api_key="initial-api-key"),
                broadcast,
                "evt-1-rotate",
            )

        assert connect_mock.call_count == 2
        assert any(m.get("status") == "final" and m.get("text") == "Transcript with rotated key" for m in broadcasts)

    async def test_sarvam_transient_failure_reconnects_with_bounded_backoff(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        good_ws = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "Recovered text"}},
            ],
            close_on_end=False,
        )
        process = _FakeProcess([b"\x01\x02"])
        broadcasts: list[dict] = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        connect_mock = MagicMock(side_effect=[OSError("temporary network glitch"), good_ws])
        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), broadcast, "evt-1-hi"
            )

        assert connect_mock.call_count == 2
        assert any(m.get("status") == "final" and m.get("text") == "Recovered text" for m in broadcasts)

    async def test_sarvam_gives_up_after_max_transient_reconnect_attempts(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        process = _FakeProcess([b"\x01\x02"])
        connect_mock = MagicMock(side_effect=OSError("persistent network failure"))

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "MAX_RECONNECT_ATTEMPTS", 3),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            with pytest.raises(FatalTranscriptionError):
                await SarvamProvider().run_stream(
                    process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
                )

        assert connect_mock.call_count == 3

    @pytest.mark.parametrize(
        "error_event",
        [
            {"type": "error", "data": {"code": 401, "error": "Invalid API key"}},
            {"type": "error", "data": {"code": 403, "error": "Forbidden"}},
            {"type": "error", "data": {"code": "unauthorized", "message": "Unauthorized"}},
            {
                "type": "error",
                "data": {"code": "invalid_request", "is_fatal": True, "status_code": 400, "message": "Bad param"},
            },
        ],
    )
    async def test_sarvam_fatal_error_event_does_not_reconnect(self, error_event):
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        ws = _FakeSarvamWebSocket(server_messages=[error_event], close_on_end=False)
        process = _FakeProcess([0.05, b"\x01\x02"])
        connect_mock = MagicMock(return_value=ws)

        with patch("websockets.connect", connect_mock):
            with pytest.raises(FatalTranscriptionError):
                await SarvamProvider().run_stream(
                    process, "hi-IN", "saaras:v3", ProviderConfig(api_key="bad-key"), AsyncMock(), "evt-1-hi"
                )

        connect_mock.assert_called_once()

    async def test_sarvam_vad_events_handled_without_disrupting_stream(self):
        from portal.transcription.providers.sarvam import SarvamProvider

        ws = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "events", "data": {"signal_type": "START_SPEECH"}},
                {"type": "data", "data": {"transcript": "Speech detected"}},
                {"type": "events", "data": {"signal_type": "END_SPEECH"}},
            ],
            close_on_end=True,
        )
        process = _FakeProcess([b"\x01\x02"])
        broadcasts: list[dict] = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        with patch("websockets.connect", return_value=ws):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), broadcast, "evt-1-hi"
            )

        assert any(m.get("status") == "final" and m.get("text") == "Speech detected" for m in broadcasts)

    @pytest.mark.parametrize("model_variant", ["", "   ", None, "saaras:v3"])
    async def test_sarvam_valid_and_empty_model_variants_resolve_to_v3(self, model_variant):
        from portal.transcription.providers.sarvam import build_sarvam_ws_url, validate_sarvam_model

        assert validate_sarvam_model(model_variant) == "saaras:v3"
        query = parse_qs(urlparse(build_sarvam_ws_url("hi-IN", model_variant)).query)
        assert query["model"] == ["saaras:v3"]

    @pytest.mark.parametrize("invalid_model", ["tiny", "saaras:v3-realtime", "saaras:v4", "nova-2"])
    async def test_sarvam_invalid_model_variant_rejected_before_connect(self, invalid_model):
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider, validate_sarvam_model

        with pytest.raises(ValueError, match="Unsupported Sarvam model"):
            validate_sarvam_model(invalid_model)

        with patch("websockets.connect") as mock_connect:
            with pytest.raises(FatalTranscriptionError, match="Unsupported Sarvam model"):
                await SarvamProvider().run_stream(
                    _FakeProcess([b"\x01\x02"]),
                    "hi-IN",
                    invalid_model,
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "evt-1-hi",
                )
        mock_connect.assert_not_called()

    async def test_sarvam_post_handshake_immediate_close_stops_after_max_attempts(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        sockets = [_FakeSarvamWebSocket(auto_close=True) for _ in range(5)]
        process = _FakeProcess([b"\x01\x02", 0.02] * 10)
        connect_mock = MagicMock(side_effect=sockets)

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "MAX_RECONNECT_ATTEMPTS", 3),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            with pytest.raises(FatalTranscriptionError):
                await SarvamProvider().run_stream(
                    process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
                )

        assert connect_mock.call_count == 3

    async def test_sarvam_resets_retry_counter_after_transcript_progress(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        ws_progress_then_drop = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "First utterance"}},
            ],
            auto_close=True,
        )
        ws_recovered = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "Second utterance"}},
            ],
            close_on_end=True,
        )
        process = _FakeProcess([b"\x01\x02", 0.02, b"\x03\x04"])
        broadcasts: list[dict] = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        connect_mock = MagicMock(
            side_effect=[
                OSError("glitch-1"),
                OSError("glitch-2"),
                ws_progress_then_drop,
                OSError("glitch-3"),
                ws_recovered,
            ]
        )

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "MAX_RECONNECT_ATTEMPTS", 3),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), broadcast, "evt-1-hi"
            )

        assert connect_mock.call_count == 5
        texts = [m.get("text") for m in broadcasts if m.get("status") == "final"]
        assert texts == ["First utterance", "Second utterance"]

    async def test_sarvam_eof_with_usable_ws_and_receiver_parse_error_sends_flush_without_reconnect(self):
        from portal.transcription.providers.sarvam import SarvamProvider

        ws = _FakeSarvamWebSocket(receive_error=ValueError("malformed frame"), closed=False, close_on_end=False)
        process = _FakeProcess([])
        connect_mock = MagicMock(return_value=ws)

        with patch("websockets.connect", connect_mock):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
            )

        connect_mock.assert_called_once()
        assert {"type": "flush"} in ws.sent

    async def test_sarvam_eof_with_broken_ws_does_not_send_flush_or_reconnect(self):
        from websockets.exceptions import WebSocketException

        from portal.transcription.providers.sarvam import SarvamProvider

        class _BrokenWSCloseError(WebSocketException):
            code = 1006

        ws = _FakeSarvamWebSocket(
            receive_error=_BrokenWSCloseError("socket died"),
            closed=True,
            close_on_end=False,
        )
        process = _FakeProcess([])
        connect_mock = MagicMock(return_value=ws)

        with patch("websockets.connect", connect_mock):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
            )

        connect_mock.assert_called_once()
        assert {"type": "flush"} not in ws.sent

    async def test_sarvam_close_code_1003_distinguishes_rate_limit_from_invalid_key(self):
        from websockets.exceptions import WebSocketException

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        class _Close1003(WebSocketException):
            code = 1003

            def __init__(self, reason: str):
                super().__init__(reason)
                self.reason = reason

        good_ws = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "After rate limit"}},
            ],
            close_on_end=False,
        )
        broadcasts: list[dict] = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        rate_limit_connect = MagicMock(side_effect=[_Close1003("Rate limit exceeded"), good_ws])
        with (
            patch("websockets.connect", rate_limit_connect),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x01\x02"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast,
                "evt-1-hi",
            )
        assert rate_limit_connect.call_count == 2
        assert any(m.get("text") == "After rate limit" for m in broadcasts)

        auth_connect = MagicMock(side_effect=_Close1003("Invalid subscription key"))
        with patch("websockets.connect", auth_connect):
            with pytest.raises(FatalTranscriptionError):
                await SarvamProvider().run_stream(
                    _FakeProcess([b"\x01\x02"]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="bad-key"),
                    AsyncMock(),
                    "evt-1-hi",
                )
        auth_connect.assert_called_once()

    async def test_sarvam_transient_429_error_event_retries_and_recovers(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        ws_429 = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "error", "data": {"code": 429, "error": "rate limit exceeded", "status_code": 429}},
            ],
            close_on_end=False,
        )
        ws_ok = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "Recovered after 429"}},
            ],
            close_on_end=True,
        )
        broadcasts: list[dict] = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        connect_mock = MagicMock(side_effect=[ws_429, ws_ok])
        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([0.02, b"\x01\x02"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast,
                "evt-1-hi",
            )

        assert connect_mock.call_count == 2
        assert any(m.get("text") == "Recovered after 429" for m in broadcasts)

    async def test_sarvam_retains_in_flight_chunk_on_send_failure_and_avoids_duplication(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _SendFailWebSocket(_FakeSarvamWebSocket):
            def __init__(self, fail_on_audio_index: int, **kwargs):
                super().__init__(**kwargs)
                self._fail_on_audio_index = fail_on_audio_index
                self._audio_send_attempts = 0

            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                if isinstance(payload.get("audio"), dict):
                    self._audio_send_attempts += 1
                    if self._audio_send_attempts == self._fail_on_audio_index:
                        raise OSError("broken pipe during audio send")
                await super().send(raw)

        c1 = b"\x01\x01\x01\x01"
        c2 = b"\x02\x02\x02\x02"
        c3 = b"\x03\x03\x03\x03"
        ws_fail = _SendFailWebSocket(fail_on_audio_index=2, close_on_end=False)
        ws_ok = _FakeSarvamWebSocket(close_on_end=True)
        process = _FakeProcess([c1, c2, 0.01, c3])
        connect_mock = MagicMock(side_effect=[ws_fail, ws_ok])

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
            )

        assert connect_mock.call_count == 2

        def extract_audio(ws):
            return [base64.b64decode(m["audio"]["data"]) for m in ws.sent if isinstance(m.get("audio"), dict)]

        assert extract_audio(ws_fail) == [c1]
        assert extract_audio(ws_ok) == [c2, c3]

    async def test_sarvam_drains_stdout_during_backoff_and_drops_oldest_on_overflow(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        chunks = [bytes([i]) * 8 for i in range(1, 6)]
        read_log: list[int] = []

        class _BackoffGatedStdout:
            def __init__(self, items: list[bytes]):
                self._items = list(items)
                self._idx = 0
                self.backoff_entered = asyncio.Event()
                self.all_read = asyncio.Event()

            async def read(self, _n: int = 4096) -> bytes:
                if self._idx == 1:
                    await self.backoff_entered.wait()
                if self._idx < len(self._items):
                    item = self._items[self._idx]
                    self._idx += 1
                    read_log.append(self._idx)
                    if self._idx == len(self._items):
                        self.all_read.set()
                    return item
                return b""

        class _Proc:
            def __init__(self, stdout):
                self.returncode = None
                self.stdout = stdout

        stdout = _BackoffGatedStdout(chunks)
        process = _Proc(stdout)
        ws_ok = _FakeSarvamWebSocket(close_on_end=True)

        real_wait_for = asyncio.wait_for

        async def _wait_for_with_backoff_hook(coro, timeout=None, **kwargs):
            if timeout == 2.0:
                stdout.backoff_entered.set()
                await real_wait_for(stdout.all_read.wait(), timeout=1.0)
                await asyncio.sleep(0)
                if hasattr(coro, "close"):
                    coro.close()
                raise TimeoutError
            return await real_wait_for(coro, timeout=timeout, **kwargs)

        connect_calls = 0

        def _connect(_url, **_kwargs):
            nonlocal connect_calls
            connect_calls += 1
            if connect_calls == 1:
                raise OSError("temporary disconnect")
            assert stdout.all_read.is_set()
            return ws_ok

        with (
            patch("websockets.connect", side_effect=_connect),
            patch.object(sarvam, "MAX_AUDIO_BUFFER_CHUNKS", 2),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 2.0),
            patch.object(sarvam.asyncio, "wait_for", side_effect=_wait_for_with_backoff_hook),
        ):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
            )

        assert connect_calls == 2
        assert len(read_log) == 5
        sent_audio = [base64.b64decode(m["audio"]["data"]) for m in ws_ok.sent if isinstance(m.get("audio"), dict)]
        assert sent_audio == chunks[-2:]

    async def test_sarvam_overflow_drops_stale_pending_chunk_when_buffer_fills(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        c1, c2, c3 = b"chunk-01", b"chunk-02", b"chunk-03"

        class _GateChunksStdout:
            def __init__(self):
                self._step = 0
                self.release_overflow = asyncio.Event()
                self.all_read = asyncio.Event()

            async def read(self, _n: int = 4096) -> bytes:
                self._step += 1
                if self._step == 1:
                    return c1
                if self._step == 2:
                    await self.release_overflow.wait()
                    return c2
                if self._step == 3:
                    return c3
                self.all_read.set()
                return b""

        class _Proc:
            def __init__(self, stdout):
                self.returncode = None
                self.stdout = stdout

        stdout = _GateChunksStdout()
        process = _Proc(stdout)

        class _SendFailFirstChunkWS(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                if isinstance(payload.get("audio"), dict):
                    stdout.release_overflow.set()
                    raise OSError("send failed on c1")
                await super().send(raw)

        class _WaitOverflowWS(_FakeSarvamWebSocket):
            async def __aenter__(self):
                await asyncio.wait_for(stdout.all_read.wait(), timeout=1.0)
                return await super().__aenter__()

        ws_fail = _SendFailFirstChunkWS(close_on_end=False)
        ws_ok = _WaitOverflowWS(close_on_end=True)

        connect_mock = MagicMock(side_effect=[ws_fail, ws_ok])

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "MAX_AUDIO_BUFFER_CHUNKS", 2),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                process,
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "evt-1-hi",
            )

        assert connect_mock.call_count == 2
        sent_audio = [base64.b64decode(m["audio"]["data"]) for m in ws_ok.sent if isinstance(m.get("audio"), dict)]
        assert sent_audio == [c2, c3]

    async def test_sarvam_eof_during_backoff_with_empty_buffer_exits_without_extra_connect(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _EofAfterChunkStdout:
            def __init__(self):
                self._step = 0
                self.trigger_eof = asyncio.Event()

            async def read(self, _n: int = 4096) -> bytes:
                self._step += 1
                if self._step == 1:
                    return b"only-chunk"
                await self.trigger_eof.wait()
                return b""

        class _Proc:
            def __init__(self, stdout):
                self.returncode = None
                self.stdout = stdout

        class _SignalOnAudioWS(_FakeSarvamWebSocket):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.audio_sent = asyncio.Event()

            async def send(self, raw: str) -> None:
                await super().send(raw)
                if isinstance(json.loads(raw).get("audio"), dict):
                    self.audio_sent.set()

        stdout = _EofAfterChunkStdout()
        process = _Proc(stdout)
        ws1 = _SignalOnAudioWS(auto_close=False)
        connect_mock = MagicMock(return_value=ws1)
        entered_backoff = asyncio.Event()
        real_wait_for = asyncio.wait_for

        async def _track_backoff(coro, timeout=None, **kwargs):
            if timeout == 5.0:
                entered_backoff.set()
            return await real_wait_for(coro, timeout=timeout, **kwargs)

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 5.0),
            patch.object(sarvam.asyncio, "wait_for", side_effect=_track_backoff),
        ):
            task = asyncio.create_task(
                SarvamProvider().run_stream(
                    process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
                )
            )
            await real_wait_for(ws1.audio_sent.wait(), timeout=1.0)
            ws1.close_server_stream()
            await real_wait_for(entered_backoff.wait(), timeout=1.0)
            stdout.trigger_eof.set()
            await real_wait_for(task, timeout=0.5)

        connect_mock.assert_called_once()

    async def test_sarvam_eof_during_backoff_with_buffered_audio_flushes_on_reconnect(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        ws_ok = _FakeSarvamWebSocket(close_on_end=True)
        process = _FakeProcess([b"final-buffered"])
        connect_mock = MagicMock(side_effect=[OSError("blip"), ws_ok])

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.01),
        ):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
            )

        assert connect_mock.call_count == 2
        assert any(
            isinstance(m.get("audio"), dict) and base64.b64decode(m["audio"]["data"]) == b"final-buffered"
            for m in ws_ok.sent
        )
        assert ws_ok.sent[-1] == {"type": "flush"}

    async def test_sarvam_no_leaked_tasks_after_run_stream(self):
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        baseline = set(asyncio.all_tasks())
        ws_ok = _FakeSarvamWebSocket(close_on_end=True)
        with patch("websockets.connect", return_value=ws_ok):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x01\x02"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "evt-1-hi",
            )
        await asyncio.sleep(0)
        assert set(asyncio.all_tasks()) == baseline

        ws_fatal = _FakeSarvamWebSocket(
            server_messages=[{"type": "error", "data": {"code": 401, "error": "Nope", "status_code": 401}}],
            close_on_end=False,
        )
        with patch("websockets.connect", return_value=ws_fatal):
            with pytest.raises(FatalTranscriptionError):
                await SarvamProvider().run_stream(
                    _FakeProcess([b"\x01\x02", 0.5]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="bad"),
                    AsyncMock(),
                    "evt-1-hi",
                )
        await asyncio.sleep(0)
        assert set(asyncio.all_tasks()) == baseline

    async def test_sarvam_buffer_stale_ack_after_eviction_does_not_clear_newer_pending(self):
        from portal.transcription.providers.sarvam import _BoundedAudioBuffer

        buf = _BoundedAudioBuffer(max_chunks=2)
        await buf.push(b"c0")
        await buf.push(b"c1")

        item0 = await buf.next_chunk_or_eof()
        assert item0 == (0, b"c0")

        await buf.push(b"c2")
        assert buf.dropped_chunks == 1

        buf.ack_sent(0)
        await buf.mark_eof()
        assert not buf.stream_ended_event.is_set()

        item1 = await buf.next_chunk_or_eof()
        assert item1 == (1, b"c1")
        buf.ack_sent(0)
        assert not buf.stream_ended_event.is_set()
        assert await buf.next_chunk_or_eof() == (1, b"c1")

        buf.ack_sent(1)
        item2 = await buf.next_chunk_or_eof()
        assert item2 == (2, b"c2")
        buf.ack_sent(2)
        assert buf.stream_ended_event.is_set()
        assert await buf.next_chunk_or_eof() is None

    async def test_sarvam_replays_in_flight_chunk_before_already_queued_chunks(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        c1, c2 = b"queued-first", b"queued-secnd"

        class _TwoChunksThenWaitStdout:
            def __init__(self):
                self._items = [c1, c2]
                self._idx = 0
                self.both_read = asyncio.Event()

            async def read(self, _n: int = 4096) -> bytes:
                if self._idx < len(self._items):
                    val = self._items[self._idx]
                    self._idx += 1
                    if self._idx == len(self._items):
                        self.both_read.set()
                    return val
                return b""

        class _Proc:
            def __init__(self, stdout):
                self.returncode = None
                self.stdout = stdout

        stdout = _TwoChunksThenWaitStdout()
        process = _Proc(stdout)

        class _FailAfterBothQueuedWS(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                if isinstance(json.loads(raw).get("audio"), dict):
                    await asyncio.wait_for(stdout.both_read.wait(), timeout=1.0)
                    raise OSError("fail sending c1 while c2 already queued")
                await super().send(raw)

        ws1 = _FailAfterBothQueuedWS(close_on_end=False)
        ws2 = _FakeSarvamWebSocket(close_on_end=True)
        connect_mock = MagicMock(side_effect=[ws1, ws2])

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
            )

        assert connect_mock.call_count == 2
        sent_ws2 = [base64.b64decode(m["audio"]["data"]) for m in ws2.sent if isinstance(m.get("audio"), dict)]
        assert sent_ws2 == [c1, c2]

    async def test_sarvam_retains_pending_chunk_across_chained_reconnect_failures(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        c1, c2 = b"chain-01", b"chain-02"

        class _FailFirstAudioWS(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                if isinstance(json.loads(raw).get("audio"), dict):
                    raise OSError("ws1 failed sending c1")
                await super().send(raw)

        ws1 = _FailFirstAudioWS(close_on_end=False)
        ws3_ok = _FakeSarvamWebSocket(close_on_end=True)
        connect_mock = MagicMock(side_effect=[ws1, OSError("ws2 connection failed"), ws3_ok])

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([c1, c2]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "evt-1-hi",
            )

        assert connect_mock.call_count == 3
        sent_ws3 = [base64.b64decode(m["audio"]["data"]) for m in ws3_ok.sent if isinstance(m.get("audio"), dict)]
        assert sent_ws3 == [c1, c2]

    async def test_sarvam_clean_receiver_close_at_clean_eof_with_none_returncode(self, caplog):
        import logging

        from portal.transcription.providers.sarvam import SarvamProvider

        class _CloseAfterOneChunkWS(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                await super().send(raw)
                if isinstance(json.loads(raw).get("audio"), dict):
                    self.close_server_stream()

        ws = _CloseAfterOneChunkWS(close_on_end=False)
        process = _FakeProcess([b"\xaa\xbb"])
        assert process.returncode is None
        connect_mock = MagicMock(return_value=ws)

        with (
            caplog.at_level(logging.ERROR, logger="portal.transcription.providers.sarvam"),
            patch("websockets.connect", connect_mock),
        ):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
            )

        connect_mock.assert_called_once()
        assert not [rec for rec in caplog.records if rec.levelno >= logging.ERROR]

    async def test_sarvam_ffmpeg_exit_with_trailing_stdout_drains_all_chunks(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        tail1, tail2 = b"tail-1", b"tail-2"

        class _ExitingProcess:
            def __init__(self):
                self.returncode = None
                self.stdout = self
                self._step = 0
                self.release_tail = asyncio.Event()

            async def read(self, _n: int = 4096) -> bytes:
                self._step += 1
                if self._step == 1:
                    await self.release_tail.wait()
                    return tail1
                if self._step == 2:
                    return tail2
                return b""

        process = _ExitingProcess()

        class _FlushTailWS(_FakeSarvamWebSocket):
            async def __aenter__(self):
                process.returncode = 0
                process.release_tail.set()
                return await super().__aenter__()

        ws_ok = _FlushTailWS(close_on_end=True)
        connect_mock = MagicMock(side_effect=[OSError("initial glitch"), ws_ok])

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                process, "hi-IN", "saaras:v3", ProviderConfig(api_key="sarvam-secret"), AsyncMock(), "evt-1-hi"
            )

        assert connect_mock.call_count == 2
        sent_audio = [base64.b64decode(m["audio"]["data"]) for m in ws_ok.sent if isinstance(m.get("audio"), dict)]
        assert sent_audio == [tail1, tail2]

    async def test_sarvam_stdout_read_oserror_escapes_without_ws_retries(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        class _BrokenPipeStdout:
            async def read(self, _n: int = 4096) -> bytes:
                raise OSError("Bad file descriptor")

        class _BrokenProc:
            returncode = None
            stdout = _BrokenPipeStdout()

        ws = _FakeSarvamWebSocket(close_on_end=False)
        connect_mock = MagicMock(return_value=ws)

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            with pytest.raises(OSError, match="Bad file descriptor") as exc_info:
                await SarvamProvider().run_stream(
                    _BrokenProc(),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "evt-1-hi",
                )

        assert not isinstance(exc_info.value, FatalTranscriptionError)
        connect_mock.assert_called_once()

        class _FailAfterConnectStdout:
            def __init__(self):
                self.allow_fail = asyncio.Event()

            async def read(self, _n: int = 4096) -> bytes:
                await self.allow_fail.wait()
                raise OSError("Bad file descriptor")

        proc2 = type("_Proc2", (), {"returncode": None, "stdout": _FailAfterConnectStdout()})()
        entered_backoff = asyncio.Event()
        real_wait_for = asyncio.wait_for

        async def _backoff_hook(coro, timeout=None, **kwargs):
            if timeout == 5.0:
                entered_backoff.set()
            return await real_wait_for(coro, timeout=timeout, **kwargs)

        connect_mock2 = MagicMock(side_effect=OSError("transient ws blip"))
        with (
            patch("websockets.connect", connect_mock2),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 5.0),
            patch.object(sarvam.asyncio, "wait_for", side_effect=_backoff_hook),
        ):
            task = asyncio.create_task(
                SarvamProvider().run_stream(
                    proc2,
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "evt-1-hi",
                )
            )
            await real_wait_for(entered_backoff.wait(), timeout=1.0)
            proc2.stdout.allow_fail.set()
            with pytest.raises(OSError, match="Bad file descriptor"):
                await real_wait_for(task, timeout=0.5)

    async def test_sarvam_ignores_malformed_and_unknown_ws_frames_without_reconnect(self, caplog):
        import logging

        from portal.transcription.providers.sarvam import SarvamProvider

        ws = _FakeSarvamWebSocket(close_on_end=False)
        raw_frames = [
            "{not-valid-json",
            b"\xff\xfe\xfd",
            "[1, 2, 3]",
            "42",
            '"just a string"',
            json.dumps({"text": "missing type field"}),
            json.dumps({"type": 123, "text": "non-string type"}),
            json.dumps({"type": ["data"], "text": "list type"}),
            json.dumps({"type": "data", "data": 999}),
            json.dumps({"type": "data", "data": {"transcript": ["bad", "list"]}}),
            json.dumps({"type": "data", "data": {"transcript": {"bad": "dict"}}}),
            json.dumps({"type": "events", "data": {"signal_type": "START_SPEECH"}}),
            json.dumps({"type": "data", "data": {"transcript": "Valid final."}}),
        ]
        for frame in raw_frames:
            ws._incoming.put_nowait(frame)

        broadcasts: list[dict] = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        connect_mock = MagicMock(return_value=ws)
        with (
            caplog.at_level(logging.WARNING, logger="portal.transcription.providers.sarvam"),
            patch("websockets.connect", connect_mock),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x01\x02"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast,
                "evt-1-hi",
            )

        connect_mock.assert_called_once()
        assert [m.get("text") for m in broadcasts if m.get("status") == "final"] == ["Valid final."]
        assert not [m for m in broadcasts if m.get("status") == "clear"]

    async def test_sarvam_malformed_fatal_api_error_is_still_fatal(self):
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        ws = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "error", "data": {"code": 401, "error": {"reason": "bad key"}}},
            ],
            close_on_end=False,
        )
        connect_mock = MagicMock(return_value=ws)

        with patch("websockets.connect", connect_mock):
            with pytest.raises(FatalTranscriptionError):
                await SarvamProvider().run_stream(
                    _FakeProcess([b"\x01\x02", 0.05]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "evt-1-hi",
                )

        connect_mock.assert_called_once()

    async def test_sarvam_clears_stale_partial_on_reconnect_while_preserving_finals(self):
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        ws1 = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "First finalized."}},
            ],
            receive_error=OSError("drop mid-stream"),
            close_on_end=False,
        )
        ws2 = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": ""}},
                {"type": "data", "data": {"transcript": "Second finalized."}},
            ],
            close_on_end=True,
        )

        broadcasts: list[dict] = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        connect_mock = MagicMock(side_effect=[ws1, ws2])
        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x01\x02", 0.02, b"\x03\x04"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast,
                "evt-1-hi",
            )

        assert connect_mock.call_count == 2
        statuses = [(m.get("status"), m.get("text")) for m in broadcasts]
        assert ("final", "First finalized.") in statuses
        assert ("clear", "") in statuses
        assert ("final", "Second finalized.") in statuses

    async def test_sarvam_outage_logging_throttles_retries_and_resets_on_transcript(self, caplog):
        import logging

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        ws_recover_1 = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "Recovered once."}},
            ],
            receive_error=OSError("drop after recovery"),
            close_on_end=False,
        )
        ws_recover_2 = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "Recovered twice."}},
            ],
            close_on_end=True,
        )
        connect_mock = MagicMock(
            side_effect=[
                OSError("outage1-1"),
                OSError("outage1-2"),
                OSError("outage1-3"),
                ws_recover_1,
                OSError("outage2-1"),
                OSError("outage2-2"),
                ws_recover_2,
            ]
        )

        with (
            caplog.at_level(logging.WARNING, logger="portal.transcription.providers.sarvam"),
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x01\x02", 0.02, b"\x03\x04"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "evt-1-hi",
            )

        sarvam_records = [r for r in caplog.records if r.name == "portal.transcription.providers.sarvam"]
        error_msgs = [r.getMessage() for r in sarvam_records if r.levelno == logging.ERROR]
        warning_msgs = [r.getMessage() for r in sarvam_records if r.levelno == logging.WARNING]
        assert len(error_msgs) == 2
        assert "outage1-1" in error_msgs[0]
        assert "drop after recovery" in error_msgs[1]
        assert len(warning_msgs) == 4

    async def test_sarvam_exhausted_outage_logs_initial_and_terminal_errors_only(self, caplog):
        import logging

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        connect_mock = MagicMock(side_effect=OSError("network down"))
        with (
            caplog.at_level(logging.WARNING, logger="portal.transcription.providers.sarvam"),
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            with pytest.raises(FatalTranscriptionError):
                await SarvamProvider().run_stream(
                    _FakeProcess([b"\x01\x02", 0.2]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "evt-1-hi",
                )

        sarvam_records = [r for r in caplog.records if r.name == "portal.transcription.providers.sarvam"]
        error_msgs = [r.getMessage() for r in sarvam_records if r.levelno == logging.ERROR]
        warning_msgs = [r.getMessage() for r in sarvam_records if r.levelno == logging.WARNING]
        assert len(error_msgs) == 2
        assert "Sarvam WS connection error (1/5)" in error_msgs[0]
        assert "Giving up" in error_msgs[1]
        assert len(warning_msgs) == 4

    async def test_sarvam_propagates_programming_errors_and_cancellation(self):
        from portal.transcription.providers.sarvam import SarvamProvider

        ws = _FakeSarvamWebSocket(
            server_messages=[
                {"type": "data", "data": {"transcript": "Trigger bug."}},
            ],
            close_on_end=False,
        )

        async def buggy_broadcast(_booth_id, _payload):
            raise TypeError("unexpected callback type bug")

        connect_mock = MagicMock(return_value=ws)
        with patch("websockets.connect", connect_mock):
            with pytest.raises(TypeError, match="unexpected callback type bug"):
                await SarvamProvider().run_stream(
                    _FakeProcess([b"\x01\x02", 0.05]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    buggy_broadcast,
                    "evt-1-hi",
                )
        connect_mock.assert_called_once()

        entered_backoff = asyncio.Event()
        real_wait_for = asyncio.wait_for

        async def _hook(coro, timeout=None, **kwargs):
            if timeout == 5.0:
                entered_backoff.set()
            return await real_wait_for(coro, timeout=timeout, **kwargs)

        from portal.transcription.providers import sarvam

        cancel_connect = MagicMock(side_effect=OSError("blip"))
        with (
            patch("websockets.connect", cancel_connect),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 5.0),
            patch.object(sarvam.asyncio, "wait_for", side_effect=_hook),
        ):
            task = asyncio.create_task(
                SarvamProvider().run_stream(
                    _FakeProcess([b"\x01\x02", 1.0]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "evt-1-hi",
                )
            )
            await real_wait_for(entered_backoff.wait(), timeout=1.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        cancel_connect.assert_called_once()

    async def test_sarvam_stdout_reader_aligns_odd_pcm_reads_and_discards_trailing_eof_byte(self):
        from portal.transcription.providers.sarvam import SarvamProvider

        ws1 = _FakeSarvamWebSocket(close_on_end=True)
        with patch("websockets.connect", return_value=ws1):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x01\x02\x03", b"\x04\x05\x06", b"\x07"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "evt-1-hi",
            )
        sent_chunks_1 = [base64.b64decode(m["audio"]["data"]) for m in ws1.sent if isinstance(m.get("audio"), dict)]
        assert all(len(c) > 0 and len(c) % 2 == 0 for c in sent_chunks_1)
        assert b"".join(sent_chunks_1) == b"\x01\x02\x03\x04\x05\x06"
        assert sent_chunks_1 == [b"\x01\x02", b"\x03\x04\x05\x06"]

        ws2 = _FakeSarvamWebSocket(close_on_end=True)
        with patch("websockets.connect", return_value=ws2):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\xaa", b"\xbb"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "evt-1-hi",
            )
        sent_chunks_2 = [base64.b64decode(m["audio"]["data"]) for m in ws2.sent if isinstance(m.get("audio"), dict)]
        assert sent_chunks_2 == [b"\xaa\xbb"]

        ws3 = _FakeSarvamWebSocket(close_on_end=True)
        with patch("websockets.connect", return_value=ws3):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x99"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "evt-1-hi",
            )
        sent_chunks_3 = [m for m in ws3.sent if isinstance(m.get("audio"), dict)]
        assert sent_chunks_3 == []
        assert {"type": "flush"} in ws3.sent

    async def test_sarvam_detected_language_propagates_and_resets_between_utterances(self):
        """Auto-detected language reaches translation and resets between utterances."""
        from portal.transcription.aggregator import CaptionAggregator
        from portal.transcription.providers.sarvam import SarvamProvider
        from portal.translations.worker import TranslationWorker

        server_messages = [
            {
                "type": "data",
                "data": {
                    "transcript": "नमस्ते दुनिया",
                    "language_code": "hi-IN",
                },
            },
            {
                "type": "data",
                "data": {
                    "transcript": "second utterance without language",
                },
            },
        ]
        ws = _FakeSarvamWebSocket(server_messages=server_messages, close_on_end=True)
        handle_mock = AsyncMock()

        with (
            patch("websockets.connect", return_value=ws),
            patch.object(CaptionAggregator, "_allocate_booth_sequence", AsyncMock(side_effect=[(1, None), (2, None)])),
            patch("portal.database.save_transcript_segment", AsyncMock(side_effect=[101, 102])),
            patch.object(TranslationWorker, "handle_translation", handle_mock),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([]),
                "unknown",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "conf-1-hi",
                room_id=1,
            )
            await asyncio.sleep(0.05)

        assert handle_mock.call_count == 2
        assert handle_mock.call_args_list[0].kwargs.get("detected_language") == "hi"
        assert handle_mock.call_args_list[1].kwargs.get("detected_language") is None

    async def test_sarvam_detected_language_isolated_across_booths(self):
        """Aggregator isolates detected language per booth without crosstalk."""
        from portal.transcription.aggregator import CaptionAggregator

        aggregator = CaptionAggregator(AsyncMock(), room_id=1)
        aggregator.note_source_language("booth-hi", "hi")
        aggregator.note_source_language("booth-ta", "ta")

        assert aggregator._get_state("booth-hi").source_language == "hi"
        assert aggregator._get_state("booth-ta").source_language == "ta"

        await aggregator.handle_final("booth-hi", "hello")
        assert aggregator._get_state("booth-hi").source_language is None
        assert aggregator._get_state("booth-ta").source_language == "ta"

    async def test_sarvam_long_utterances_and_revised_transcripts_publish_cleanly(self):
        """Long utterances (>50 words), revised transcripts, and empty texts handle cleanly."""
        from portal.transcription.providers.sarvam import SarvamProvider

        words_55 = " ".join(f"word{i}" for i in range(55))
        server_messages = [
            {"type": "data", "data": {"transcript": words_55}},
            {"type": "data", "data": {"transcript": "corrected word0 and remainder"}},
            {"type": "data", "data": {"transcript": ""}},
            {"type": "data", "data": {"transcript": "unrelated new utterance"}},
        ]
        ws = _FakeSarvamWebSocket(server_messages=server_messages, close_on_end=True)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        with patch("websockets.connect", return_value=ws):
            await SarvamProvider().run_stream(
                _FakeProcess([]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )

        finals = [p for _, p in broadcasts if p.get("status") == "final"]
        clears = [p for _, p in broadcasts if p.get("status") == "clear"]

        assert len(finals) == 3
        assert finals[0]["text"] == words_55
        assert finals[1]["text"] == "corrected word0 and remainder"
        assert finals[2]["text"] == "unrelated new utterance"

        assert finals[0]["seq"] < finals[1]["seq"] < finals[2]["seq"]
        assert finals[0]["segment_id"] != finals[1]["segment_id"] != finals[2]["segment_id"]
        assert len(clears) >= 1

    async def test_sarvam_event_driven_eof_exits_promptly_without_waiting_timeout(self, caplog):
        """Final transcript arriving while WS remains open exits immediately without waiting 8s."""
        import logging
        import time

        from portal.transcription.providers.sarvam import SarvamProvider

        class _PromptFlushOpenWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    await asyncio.sleep(0.05)
                    await self._incoming.put(
                        json.dumps({"type": "data", "data": {"transcript": "Prompt final response"}})
                    )

        ws = _PromptFlushOpenWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        t0 = time.monotonic()
        with (
            patch("websockets.connect", return_value=ws),
            caplog.at_level(logging.WARNING),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )
        elapsed = time.monotonic() - t0

        assert elapsed < 3.0
        final_texts = [p.get("text") for _, p in broadcasts if p.get("status") == "final"]
        assert "Prompt final response" in final_texts
        assert "Timed out waiting for Sarvam response after EOF" not in caplog.text

    async def test_sarvam_late_final_transcript_beyond_5_seconds_delivered(self, caplog):
        """Final transcript arriving after 5.2s is delivered under the 8s fallback timeout."""
        import logging

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _LateFlushWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    await asyncio.sleep(0.08)
                    await self._incoming.put(
                        json.dumps({"type": "data", "data": {"transcript": "Late arriving final sentence"}})
                    )

        ws = _LateFlushWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_DRAIN_TIMEOUT_SECONDS", 0.5),
            patch.object(sarvam, "EOF_QUIESCENCE_SECONDS", 0.05),
            caplog.at_level(logging.WARNING),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )

        final_texts = [p.get("text") for _, p in broadcasts if p.get("status") == "final"]
        assert "Late arriving final sentence" in final_texts
        assert "Timed out waiting for Sarvam response after EOF" not in caplog.text

    async def test_sarvam_no_response_after_flush_times_out_and_cleans_up(self, caplog):
        """When server sends no response to flush, timeout logs warning and cleans up."""
        import logging

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _SilentFlushWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)

        ws = _SilentFlushWebSocket(close_on_end=False)

        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_DRAIN_TIMEOUT_SECONDS", 0.05),
            caplog.at_level(logging.WARNING),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "conf-1-hi",
            )

        assert any(m.get("type") == "flush" for m in ws.sent)
        assert "Timed out waiting for Sarvam response after EOF" in caplog.text

    async def test_sarvam_empty_or_malformed_data_after_flush_does_not_falsely_complete(self, caplog):
        """Empty or malformed frames after flush do not set completion event."""
        import logging

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _MalformedFlushWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    await self._incoming.put("not-valid-json")
                    await self._incoming.put(json.dumps({"type": "data", "data": {"missing_transcript": True}}))

        ws = _MalformedFlushWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_DRAIN_TIMEOUT_SECONDS", 0.05),
            caplog.at_level(logging.WARNING),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )

        finals = [p for _, p in broadcasts if p.get("status") == "final"]
        assert finals == []
        assert "Timed out waiting for Sarvam response after EOF" in caplog.text

    async def test_sarvam_ws_closure_before_final_data_handled_cleanly(self):
        """WebSocket closure before final data arrives exits without waiting for timeout."""
        import time

        from portal.transcription.providers.sarvam import SarvamProvider

        class _CloseOnFlushWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    await self._incoming.put(None)

        ws = _CloseOnFlushWebSocket(close_on_end=False)

        t0 = time.monotonic()
        with patch("websockets.connect", return_value=ws):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "conf-1-hi",
            )
        elapsed = time.monotonic() - t0

        assert elapsed < 3.0
        assert any(m.get("type") == "flush" for m in ws.sent)

    async def test_sarvam_cancellation_during_flush_does_not_leak_tasks(self):
        """Cancellation during flush drain cleanly cancels sender and receiver without leaks."""
        from portal.transcription.providers.sarvam import SarvamProvider

        flush_received = asyncio.Event()

        class _SlowFlushWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    flush_received.set()
                    await asyncio.sleep(10.0)

        ws = _SlowFlushWebSocket(close_on_end=False)

        with patch("websockets.connect", return_value=ws):
            task = asyncio.create_task(
                SarvamProvider().run_stream(
                    _FakeProcess([b"audio-data"]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "conf-1-hi",
                )
            )
            await asyncio.wait_for(flush_received.wait(), timeout=2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    async def test_sarvam_handshake_401_fatal_error_does_not_reconnect_and_hides_secrets(self, caplog):
        """HTTP 401 handshake error fails immediately without reconnects and without leaking secrets."""
        import logging

        import websockets.exceptions as we

        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        class _Handshake401Error(we.WebSocketException):
            status_code = 401

        secret_key = "super-secret-sarvam-key-98765"
        handshake_exc = _Handshake401Error("401 Unauthorized")
        connect_mock = MagicMock(side_effect=handshake_exc)

        with (
            patch("websockets.connect", connect_mock),
            caplog.at_level(logging.DEBUG),
            pytest.raises(FatalTranscriptionError) as exc_info,
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key=secret_key),
                AsyncMock(),
                "conf-1-hi",
            )

        assert connect_mock.call_count == 1
        assert secret_key not in caplog.text
        assert secret_key not in str(exc_info.value)

    async def test_sarvam_in_flight_transcript_during_flush_does_not_falsely_complete_post_flush(self):
        """In-flight transcript during flush send does not falsely set post-flush completion event."""
        from portal.transcription.providers.sarvam import SarvamProvider

        post_flush_transcript_sent = False

        class _RaceFlushWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                nonlocal post_flush_transcript_sent
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    # While flush is being sent, a pre-flush transcript arrives
                    await self._incoming.put(
                        json.dumps({"type": "data", "data": {"transcript": "Pre-flush speech"}})
                    )
                    # Yield control to let receiver process the pre-flush transcript
                    await asyncio.sleep(0.02)
                    # Now send the actual post-flush transcript
                    post_flush_transcript_sent = True
                    await self._incoming.put(
                        json.dumps({"type": "data", "data": {"transcript": "Post-flush final speech"}})
                    )

        ws = _RaceFlushWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        with patch("websockets.connect", return_value=ws):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )

        assert post_flush_transcript_sent is True
        finals = [p.get("text") for _, p in broadcasts if p.get("status") == "final"]
        assert finals == ["Pre-flush speech", "Post-flush final speech"]

    async def test_sarvam_simultaneous_transcript_and_receiver_exit(self):
        """Simultaneous final transcript delivery and socket closure completes cleanly."""
        from portal.transcription.providers.sarvam import SarvamProvider

        class _BurstCloseWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    # Deliver transcript and close socket back-to-back
                    await self._incoming.put(
                        json.dumps({"type": "data", "data": {"transcript": "Simultaneous final"}})
                    )
                    await self._incoming.put(None)

        ws = _BurstCloseWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        with patch("websockets.connect", return_value=ws):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )

        finals = [p.get("text") for _, p in broadcasts if p.get("status") == "final"]
        assert finals == ["Simultaneous final"]

    async def test_sarvam_ws_close_4001_invalid_api_key_fails_fast_without_reconnect(self, caplog):
        """Close code 4001 (invalid API key) fails immediately without reconnecting and without leaking secrets."""
        import logging

        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        secret_key = "sarvam-invalid-key-xyz123"
        close_exc = ConnectionClosedError(rcvd=Close(4001, "Invalid API key"), sent=None)
        connect_mock = MagicMock(side_effect=close_exc)

        with (
            patch("websockets.connect", connect_mock),
            caplog.at_level(logging.DEBUG),
            pytest.raises(FatalTranscriptionError) as exc_info,
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key=secret_key),
                AsyncMock(),
                "conf-1-hi",
            )

        assert connect_mock.call_count == 1
        assert secret_key not in caplog.text
        assert secret_key not in str(exc_info.value)

    async def test_sarvam_ws_close_4003_revoked_credentials_fails_fast_without_reconnect(self):
        """Close code 4003 (forbidden/revoked credentials) fails immediately without reconnecting."""
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        close_exc = ConnectionClosedError(rcvd=Close(4003, "Forbidden: Revoked credentials"), sent=None)
        connect_mock = MagicMock(side_effect=close_exc)

        with patch("websockets.connect", connect_mock):
            with pytest.raises(FatalTranscriptionError):
                await SarvamProvider().run_stream(
                    _FakeProcess([]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "conf-1-hi",
                )

        assert connect_mock.call_count == 1

    async def test_sarvam_ws_close_1008_auth_reason_fails_fast_without_reconnect(self):
        """Close code 1008 with auth-related reason fails immediately without reconnecting."""
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        from portal.transcription.providers.base import FatalTranscriptionError
        from portal.transcription.providers.sarvam import SarvamProvider

        close_exc = ConnectionClosedError(
            rcvd=Close(1008, "Policy violation: Unauthorized, subscription expired"), sent=None
        )
        connect_mock = MagicMock(side_effect=close_exc)

        with patch("websockets.connect", connect_mock):
            with pytest.raises(FatalTranscriptionError):
                await SarvamProvider().run_stream(
                    _FakeProcess([]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "conf-1-hi",
                )

        assert connect_mock.call_count == 1

    async def test_sarvam_ws_close_1008_non_auth_reason_retries_and_recovers(self):
        """Close code 1008 with non-auth reason (e.g. rate limit/concurrency) is retryable."""
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        close_exc = ConnectionClosedError(
            rcvd=Close(1008, "Policy violation: Rate limit exceeded"), sent=None
        )
        good_ws = _FakeSarvamWebSocket(
            server_messages=[{"type": "data", "data": {"transcript": "Recovered from 1008 rate limit"}}],
            close_on_end=False,
        )
        connect_mock = MagicMock(side_effect=[close_exc, good_ws])
        broadcasts = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x01\x02"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast,
                "conf-1-hi",
            )

        assert connect_mock.call_count == 2
        assert any(m.get("text") == "Recovered from 1008 rate limit" for m in broadcasts)

    async def test_sarvam_transient_network_error_remains_retryable(self):
        """Transient network error (e.g. ConnectionResetError or code 1006) reconnects and recovers."""
        from websockets.exceptions import ConnectionClosedError

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        drop_exc = ConnectionClosedError(rcvd=None, sent=None)
        good_ws = _FakeSarvamWebSocket(
            server_messages=[{"type": "data", "data": {"transcript": "Recovered from TCP drop"}}],
            close_on_end=False,
        )
        connect_mock = MagicMock(side_effect=[drop_exc, good_ws])
        broadcasts = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x01\x02"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast,
                "conf-1-hi",
            )

        assert connect_mock.call_count == 2
        assert any(m.get("text") == "Recovered from TCP drop" for m in broadcasts)

    async def test_sarvam_retryable_server_error_remains_retryable(self):
        """Retryable server error (close code 1011 / 1013) reconnects and recovers."""
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        server_err_exc = ConnectionClosedError(rcvd=Close(1011, "Internal server error"), sent=None)
        good_ws = _FakeSarvamWebSocket(
            server_messages=[{"type": "data", "data": {"transcript": "Recovered from 1011"}}],
            close_on_end=False,
        )
        connect_mock = MagicMock(side_effect=[server_err_exc, good_ws])
        broadcasts = []

        async def broadcast(_booth_id, payload):
            broadcasts.append(payload)

        with (
            patch("websockets.connect", connect_mock),
            patch.object(sarvam, "BACKOFF_BASE_SECONDS", 0.001),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"\x01\x02"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast,
                "conf-1-hi",
            )

        assert connect_mock.call_count == 2
        assert any(m.get("text") == "Recovered from 1011" for m in broadcasts)

    def test_sarvam_is_fatal_ws_exception_classification(self):
        """Unit verification of _is_fatal_ws_exception helper across close codes and reasons."""
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        from portal.transcription.providers.sarvam import _is_fatal_ws_exception

        # Confirmed auth codes -> fatal
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(4001, "Unauthorized"), sent=None)) is True
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(4003, "Forbidden"), sent=None)) is True

        # 1008 with auth/quota reasons -> fatal
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1008, "Invalid API key"), sent=None)) is True
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1008, "Unauthorized access"), sent=None)) is True
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1008, "Quota exceeded"), sent=None)) is True

        # 1008 with rate limits or temporary reasons -> retryable (not fatal)
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1008, "Rate limit exceeded"), sent=None)) is False
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1008, "Too many requests"), sent=None)) is False
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1008, "Policy violation"), sent=None)) is False

        # 1008 with permanent config error -> fatal
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1008, "Invalid model"), sent=None)) is True
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1008, "Unsupported language"), sent=None)) is True

        # Transient codes -> retryable (not fatal)
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=None, sent=None)) is False
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1011, "Internal error"), sent=None)) is False
        assert _is_fatal_ws_exception(ConnectionClosedError(rcvd=Close(1013, "Try again later"), sent=None)) is False
        assert _is_fatal_ws_exception(OSError("Connection reset")) is False
        assert _is_fatal_ws_exception(TimeoutError()) is False

    async def test_sarvam_multiple_delayed_pre_flush_frames_followed_by_final_transcript(self):
        """Two or more delayed pre-flush frames arriving after flush do not truncate the final post-flush transcript."""
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _MultiPreFlushWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    async def deliver():
                        await asyncio.sleep(0.01)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": "Pre-flush 1"}})
                        )
                        await asyncio.sleep(0.02)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": "Pre-flush 2"}})
                        )
                        await asyncio.sleep(0.02)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": "Actual post-flush final"}})
                        )
                    asyncio.create_task(deliver())

        ws = _MultiPreFlushWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_QUIESCENCE_SECONDS", 0.08),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )

        finals = [p.get("text") for _, p in broadcasts if p.get("status") == "final"]
        assert finals == ["Pre-flush 1", "Pre-flush 2", "Actual post-flush final"]

    async def test_sarvam_multiple_post_flush_transcript_segments(self):
        """Flushed residual audio yielding multiple transcript segments are all received and delivered."""
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _MultiSegmentFlushWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    async def deliver():
                        await asyncio.sleep(0.01)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": "Segment 1"}})
                        )
                        await asyncio.sleep(0.02)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": "Segment 2"}})
                        )
                        await asyncio.sleep(0.02)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": "Segment 3"}})
                        )
                    asyncio.create_task(deliver())

        ws = _MultiSegmentFlushWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_QUIESCENCE_SECONDS", 0.08),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )

        finals = [p.get("text") for _, p in broadcasts if p.get("status") == "final"]
        assert finals == ["Segment 1", "Segment 2", "Segment 3"]

    async def test_sarvam_legitimate_final_segment_arriving_after_300ms(self):
        """A final transcript segment arriving after 350ms is delivered without being truncated."""
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _SlowInferenceWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    async def deliver():
                        await asyncio.sleep(0.35)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": "Final after 350ms"}})
                        )
                    asyncio.create_task(deliver())

        ws = _SlowInferenceWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_DRAIN_TIMEOUT_SECONDS", 1.0),
            patch.object(sarvam, "EOF_QUIESCENCE_SECONDS", 0.08),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )

        finals = [p.get("text") for _, p in broadcasts if p.get("status") == "final"]
        assert finals == ["Final after 350ms"]

    async def test_sarvam_empty_transcript_frame_followed_by_delayed_final_segment(self):
        """An empty transcript frame (silence) does not terminate drain; subsequent final segment is delivered."""
        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _EmptyThenFinalWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    async def deliver():
                        await asyncio.sleep(0.01)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": ""}})
                        )
                        await asyncio.sleep(0.03)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": "Delayed speech after silence"}})
                        )
                    asyncio.create_task(deliver())

        ws = _EmptyThenFinalWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_QUIESCENCE_SECONDS", 0.08),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )

        finals = [p.get("text") for _, p in broadcasts if p.get("status") == "final"]
        clears = [p for _, p in broadcasts if p.get("status") == "clear"]
        assert finals == ["Delayed speech after silence"]
        assert len(clears) >= 1

    async def test_sarvam_silence_no_further_frames_completes_after_quiescence_interval(self, caplog):
        """When an empty transcript (silence) or transcript arrives and no further frames arrive, drain completes after quiescence."""
        import logging
        import time

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _SilenceWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    await asyncio.sleep(0.01)
                    await self._incoming.put(
                        json.dumps({"type": "data", "data": {"transcript": ""}})
                    )

        ws = _SilenceWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        t0 = time.monotonic()
        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_QUIESCENCE_SECONDS", 0.05),
            patch.object(sarvam, "EOF_DRAIN_TIMEOUT_SECONDS", 5.0),
            caplog.at_level(logging.WARNING),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )
        elapsed = time.monotonic() - t0

        assert elapsed < 1.0
        assert "Timed out waiting for Sarvam response after EOF" not in caplog.text
        clears = [p for _, p in broadcasts if p.get("status") == "clear"]
        assert len(clears) >= 1

    async def test_sarvam_no_frames_at_all_respects_hard_deadline(self, caplog):
        """When server sends no response at all to flush, drain respects the hard deadline and logs warning."""
        import logging

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _DeadServerWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)

        ws = _DeadServerWebSocket(close_on_end=False)

        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_DRAIN_TIMEOUT_SECONDS", 0.05),
            caplog.at_level(logging.WARNING),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "conf-1-hi",
            )

        assert "Timed out waiting for Sarvam response after EOF" in caplog.text

    async def test_sarvam_continuous_frames_cannot_extend_hard_deadline(self, caplog):
        """Continuous frames arriving rapidly cannot extend the hard EOF drain deadline."""
        import logging

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        stop_feeding = asyncio.Event()

        class _InfiniteStreamWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    async def stream_forever():
                        idx = 0
                        while not stop_feeding.is_set():
                            idx += 1
                            await self._incoming.put(
                                json.dumps({"type": "data", "data": {"transcript": f"Word {idx}"}})
                            )
                            await asyncio.sleep(0.01)
                    asyncio.create_task(stream_forever())

        ws = _InfiniteStreamWebSocket(close_on_end=False)

        try:
            with (
                patch("websockets.connect", return_value=ws),
                patch.object(sarvam, "EOF_DRAIN_TIMEOUT_SECONDS", 0.08),
                patch.object(sarvam, "EOF_QUIESCENCE_SECONDS", 0.05),
                caplog.at_level(logging.WARNING),
            ):
                await SarvamProvider().run_stream(
                    _FakeProcess([b"audio-data"]),
                    "hi-IN",
                    "saaras:v3",
                    ProviderConfig(api_key="sarvam-secret"),
                    AsyncMock(),
                    "conf-1-hi",
                )

            assert "Timed out waiting for Sarvam response after EOF" in caplog.text
        finally:
            stop_feeding.set()

    async def test_sarvam_malformed_frames_do_not_reset_quiescence_timer(self, caplog):
        """Malformed frames after flush do not reset the quiescence timer."""
        import logging
        import time

        from portal.transcription.providers import sarvam
        from portal.transcription.providers.sarvam import SarvamProvider

        class _MalformedDuringQuiescenceWebSocket(_FakeSarvamWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                self.sent.append(payload)
                if payload.get("type") == "flush":
                    async def deliver():
                        await asyncio.sleep(0.01)
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"transcript": "Valid segment"}})
                        )
                        # Immediately send malformed frames
                        await asyncio.sleep(0.02)
                        await self._incoming.put("not-valid-json")
                        await self._incoming.put(
                            json.dumps({"type": "data", "data": {"missing_transcript_key": True}})
                        )
                    asyncio.create_task(deliver())

        ws = _MalformedDuringQuiescenceWebSocket(close_on_end=False)
        broadcasts = []

        async def broadcast_callback(booth_id, payload):
            broadcasts.append((booth_id, payload))

        t0 = time.monotonic()
        with (
            patch("websockets.connect", return_value=ws),
            patch.object(sarvam, "EOF_QUIESCENCE_SECONDS", 0.06),
            patch.object(sarvam, "EOF_DRAIN_TIMEOUT_SECONDS", 2.0),
            caplog.at_level(logging.WARNING),
        ):
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                broadcast_callback,
                "conf-1-hi",
            )
        elapsed = time.monotonic() - t0

        finals = [p.get("text") for _, p in broadcasts if p.get("status") == "final"]
        assert finals == ["Valid segment"]
        assert elapsed < 0.5
        assert "Timed out waiting for Sarvam response after EOF" not in caplog.text

    async def test_sarvam_clean_shutdown_without_task_leaks(self):
        """Shutdown cleanly cancels and awaits receiver and helper tasks without leaking."""
        from portal.transcription.providers.sarvam import SarvamProvider

        ws = _FakeSarvamWebSocket(
            server_messages=[{"type": "data", "data": {"transcript": "Stream text"}}],
            close_on_end=True,
        )

        with patch("websockets.connect", return_value=ws):
            tasks_before = set(asyncio.all_tasks())
            await SarvamProvider().run_stream(
                _FakeProcess([b"audio-data"]),
                "hi-IN",
                "saaras:v3",
                ProviderConfig(api_key="sarvam-secret"),
                AsyncMock(),
                "conf-1-hi",
            )
            await asyncio.sleep(0.01)
            tasks_after = set(asyncio.all_tasks()) - {asyncio.current_task()}
            for task in tasks_after - tasks_before:
                assert task.done()
