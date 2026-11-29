from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import urlencode

from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from portal.transcription.providers.base import (
    BoothTranscriptionState,
    ProviderConfig,
    TranscriptionProvider,
    is_retryable_transcription_error,
    pcm_to_wav,
)
from portal.transcription.providers.openai import get_http_client

logger = logging.getLogger(__name__)

# Allow delayed finals after audio EOF without retaining a session indefinitely.
FINAL_TRANSCRIPT_TIMEOUT_SECONDS = 3.0
REALTIME_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"


def build_realtime_url(model: str, language_code: str | None) -> str:
    """Build the ElevenLabs realtime WebSocket URL, omitting language_code for auto-detection."""
    params: list[tuple[str, str]] = [("model_id", model)]
    if language_code and language_code != "floor":
        params.append(("language_code", language_code))
    params.extend(
        [
            ("audio_format", "pcm_16000"),
            ("commit_strategy", "vad"),
        ]
    )
    return f"{REALTIME_URL}?{urlencode(params)}"


class ElevenLabsProvider(TranscriptionProvider):
    async def process_chunk(
        self,
        chunk: bytes,
        language_code: str,
        model_variant: str,
        config: ProviderConfig,
        booth_state: BoothTranscriptionState | None = None,
    ) -> str:
        api_key = config.get_key()
        if not api_key:
            logger.error("ElevenLabs API key missing")
            return ""

        wav_data = pcm_to_wav(chunk)
        headers = {"xi-api-key": api_key}
        files = {
            "file": ("audio.wav", wav_data, "audio/wav"),
        }
        data = {"model_id": model_variant, "language_code": language_code}

        client = get_http_client()
        try:
            async for attempt in AsyncRetrying(
                wait=wait_exponential(multiplier=1, min=2, max=10),
                stop=stop_after_attempt(3),
                retry=retry_if_exception(is_retryable_transcription_error),
            ):
                with attempt:
                    resp = await client.post(
                        "https://api.elevenlabs.io/v1/speech-to-text", headers=headers, files=files, data=data
                    )
                    # Surface every non-2xx (401/403/400/500…) instead of dropping the chunk silently.
                    resp.raise_for_status()
                    return resp.json().get("text", "").strip()
        except Exception as e:
            logger.error(f"ElevenLabs request failed: {e}")
            raise e
        return ""

    async def run_stream(
        self,
        process: asyncio.subprocess.Process,
        language_code: str,
        model_variant: str,
        config: ProviderConfig,
        broadcast_callback,
        booth_id: str,
        room_id: int | None = None,
    ) -> None:
        import websockets

        from portal.transcription.aggregator import CaptionAggregator

        aggregator = CaptionAggregator(broadcast_callback, room_id=room_id)
        api_key = config.get_key()
        if not api_key:
            logger.error("ElevenLabs API key missing")
            return

        # ElevenLabs Realtime WebSocket only accepts scribe_v2_realtime per the API spec.
        # Normalise any legacy "scribe_v2" value stored in the DB.
        model_variant = "scribe_v2_realtime"

        url = build_realtime_url(model_variant, language_code)
        headers = {"xi-api-key": api_key}

        consecutive_errors = 0
        while process.returncode is None:
            try:
                import base64

                import websockets

                async with websockets.connect(url, additional_headers=headers) as ws:
                    consecutive_errors = 0

                    # Wait for session initialization before sending audio
                    init_msg = await ws.recv()
                    init_data = json.loads(init_msg)
                    if init_data.get("message_type") != "session_started":
                        logger.error(f"[{booth_id}] Expected ElevenLabs session_started, got: {init_data}")
                        return

                    async def sender():
                        try:
                            while True:
                                try:
                                    chunk = await process.stdout.readexactly(4096)
                                except asyncio.IncompleteReadError as e:
                                    chunk = e.partial
                                    if not chunk:
                                        return "EOF"
                                if not chunk:
                                    return "EOF"
                                payload = {
                                    "message_type": "input_audio_chunk",
                                    "audio_base_64": base64.b64encode(chunk).decode("utf-8"),
                                    "commit": False,
                                    "sample_rate": 16000,
                                }
                                await ws.send(json.dumps(payload))
                        except Exception as e:
                            logger.error(f"[{booth_id}] ElevenLabs WS sender error: {e}")
                            return "ERROR"

                    async def receiver():
                        try:
                            async for msg in ws:
                                data = json.loads(msg)
                                message_type = data.get("message_type")
                                if (
                                    message_type == "committed_transcript"
                                    or message_type == "committed_transcript_with_timestamps"
                                ):
                                    text = data.get("text", "").strip()
                                    if text:
                                        await aggregator.handle_final(booth_id, text)
                                    else:
                                        await aggregator.handle_clear(booth_id)
                                elif message_type == "partial_transcript":
                                    text = data.get("text", "").strip()
                                    if text:
                                        await aggregator.handle_partial(booth_id, text)
                                elif message_type and "error" in message_type:
                                    logger.error(f"[{booth_id}] ElevenLabs Realtime Error: {data}")
                        except Exception as e:
                            logger.error(f"[{booth_id}] ElevenLabs WS receiver error: {e}")
                            return "ERROR"

                    sender_task = asyncio.create_task(sender())
                    receiver_task = asyncio.create_task(receiver())

                    try:
                        done, _ = await asyncio.wait([sender_task, receiver_task], return_when=asyncio.FIRST_COMPLETED)
                        if sender_task in done and sender_task.result() == "EOF":
                            # Commit does not close the socket. Keep receiving delayed finals
                            # for a bounded interval, including replies to earlier VAD commits.
                            await ws.send(
                                json.dumps(
                                    {
                                        "message_type": "input_audio_chunk",
                                        "audio_base_64": "",
                                        "commit": True,
                                        "sample_rate": 16000,
                                    }
                                )
                            )
                            try:
                                await asyncio.wait_for(receiver_task, FINAL_TRANSCRIPT_TIMEOUT_SECONDS)
                            except TimeoutError:
                                logger.debug("[%s] Final transcript drain finished", booth_id)
                            return
                        if receiver_task in done:
                            receiver_task.result()
                        raise OSError("Speech WebSocket disconnected")
                    finally:
                        for task in (sender_task, receiver_task):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(sender_task, receiver_task, return_exceptions=True)

            except Exception as e:
                consecutive_errors += 1
                logger.error(f"[{booth_id}] ElevenLabs connection failed ({consecutive_errors}): {e}")
                if consecutive_errors >= 5:
                    logger.error(f"[{booth_id}] ElevenLabs Realtime connection repeatedly failed. Giving up.")
                    break
                await asyncio.sleep(2)
