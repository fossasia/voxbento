from __future__ import annotations

import asyncio
import json
import logging

from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from portal.config import settings
from portal.globals import get_http_client
from portal.transcription.constants import RETIRED_OPENAI_REALTIME_MODELS
from portal.transcription.providers.base import (
    BoothTranscriptionState,
    ProviderConfig,
    TranscriptionProvider,
    is_retryable_transcription_error,
    pcm_to_wav,
)
from portal.transcription.realtime_turns import RealtimeTurns

logger = logging.getLogger(__name__)

# Allow delayed finals after audio EOF without retaining a session indefinitely.
FINAL_TRANSCRIPT_TIMEOUT_SECONDS = 3.0

# A transcription session is opened by intent; the model goes in the session update, not the URL.
REALTIME_TRANSCRIPTION_URL = "wss://api.openai.com/v1/realtime?intent=transcription"

# These take the expected languages as a list and reject the singular `language` alongside it.
LANGUAGES_LIST_MODELS = frozenset({"gpt-live-transcribe"})


class OpenAIProvider(TranscriptionProvider):
    # The realtime API takes 24 kHz PCM
    sample_rate = 24000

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
            logger.error("OpenAI API key missing")
            return ""
        wav_data = pcm_to_wav(chunk, sample_rate=self.sample_rate)
        headers = {"Authorization": f"Bearer {api_key}"}
        files = {"file": ("audio.wav", wav_data, "audio/wav")}
        data = {"model": model_variant, "language": language_code}
        if config.terms:
            data["prompt"] = ", ".join(config.terms)
        client = get_http_client()
        try:
            async for attempt in AsyncRetrying(
                wait=wait_exponential(multiplier=1, min=2, max=10),
                stop=stop_after_attempt(3),
                retry=retry_if_exception(is_retryable_transcription_error),
            ):
                with attempt:
                    resp = await client.post(
                        "https://api.openai.com/v1/audio/transcriptions", headers=headers, files=files, data=data
                    )
                    if "prompt" in data and resp.status_code in (400, 422):
                        data = {"model": model_variant, "language": language_code}
                        resp = await client.post(
                            "https://api.openai.com/v1/audio/transcriptions", headers=headers, files=files, data=data
                        )
                    # Surface every non-2xx (401/403/400/500…) instead of dropping the chunk silently.
                    resp.raise_for_status()
                    return resp.json().get("text", "").strip()
        except Exception as e:
            logger.error(f"OpenAI request failed: {e}")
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
        if model_variant in ("whisper-1", "gpt-4o-transcribe", "gpt-4o-mini-transcribe"):
            await super().run_stream(
                process, language_code, model_variant, config, broadcast_callback, booth_id, room_id
            )
            return
        from portal.transcription.aggregator import CaptionAggregator

        aggregator = CaptionAggregator(
            broadcast_callback, 
            room_id=room_id,
            vocabulary=config.vocabulary,
        )
        try:
            model_variant = RETIRED_OPENAI_REALTIME_MODELS.get(model_variant, model_variant)
            if model_variant in LANGUAGES_LIST_MODELS:
                language = {"languages": [language_code]}
            else:
                language = {"language": language_code}
            api_key = config.get_key()
            if not api_key:
                logger.error("OpenAI API key missing")
                return
            url = REALTIME_TRANSCRIPTION_URL
            headers = {"Authorization": f"Bearer {api_key}"}
            consecutive_errors = 0
            while process.returncode is None:
                if aggregator.streaming:
                    await aggregator.handle_clear(booth_id, broadcast_if_empty=False)
                try:
                    import base64

                    import numpy as np
                    import websockets

                    async with websockets.connect(url, additional_headers=headers) as ws:
                        consecutive_errors = 0
                        session_update = {
                            "type": "session.update",
                            "session": {
                                "type": "transcription",
                                "audio": {
                                    "input": {
                                        "format": {"type": "audio/pcm", "rate": 24000},
                                        "transcription": {"model": model_variant, **language},
                                        # Commits come from the silence check below; the streaming
                                        # transcription models reject server or semantic VAD.
                                        "turn_detection": None,
                                    }
                                },
                            },
                        }
                        await ws.send(json.dumps(session_update))

                        async def sender():
                            try:
                                silence_frames = 0
                                pending_bytes = 0
                                has_speech = False
                                while True:
                                    chunk = await process.stdout.read(4096)
                                    if not chunk:
                                        return "EOF"
                                    audio_data = np.frombuffer(chunk, dtype=np.int16)
                                    rms = np.sqrt(np.mean(np.square(audio_data.astype(np.float32))))
                                    pending_bytes += len(chunk)
                                    has_speech = has_speech or rms >= 500.0
                                    silence_frames = silence_frames + 1 if rms < 500.0 else 0
                                    await ws.send(
                                        json.dumps(
                                            {
                                                "type": "input_audio_buffer.append",
                                                "audio": base64.b64encode(chunk).decode("utf-8"),
                                            }
                                        )
                                    )
                                    early_commit = (
                                        aggregator.streaming
                                        and has_speech
                                        and pending_bytes
                                        >= self.sample_rate * 2 * settings.streaming_caption_max_seconds
                                    )
                                    if silence_frames == 12 or early_commit:
                                        await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                                        silence_frames = 0
                                        pending_bytes = 0
                                        has_speech = False
                            except Exception as e:
                                logger.error(f"[{booth_id}] OpenAI WS sender error: {e}")
                                return "ERROR"

                        async def receiver():
                            try:
                                current_transcription = ""
                                turns = RealtimeTurns(aggregator, booth_id)
                                async for msg in ws:
                                    data = json.loads(msg)
                                    event_type = data.get("type")
                                    if aggregator.streaming and event_type != "error":
                                        await turns.feed(data)
                                        continue
                                    if event_type == "conversation.item.input_audio_transcription.completed":
                                        transcript = data.get("transcript", "").strip()
                                        if transcript:
                                            await aggregator.handle_final(booth_id, transcript)
                                        current_transcription = ""
                                    elif event_type == "conversation.item.input_audio_transcription.delta":
                                        delta = data.get("delta", "")
                                        if delta:
                                            current_transcription += delta
                                            await aggregator.handle_partial(
                                                booth_id, current_transcription, finalize_on_limit=False
                                            )
                                    elif event_type == "input_audio_buffer.speech_stopped":
                                        if current_transcription:
                                            await aggregator.handle_clear(booth_id)
                                        current_transcription = ""
                                    elif event_type in ("error", "conversation.item.input_audio_transcription.failed"):
                                        # A rejected session update otherwise looks like silence.
                                        error = data.get("error") or {}
                                        logger.warning(
                                            "[%s] OpenAI realtime %s: %s", booth_id, event_type, error.get("message")
                                        )
                            except Exception as e:
                                logger.error(f"[{booth_id}] OpenAI WS receiver error: {e}")
                                return "ERROR"

                        sender_task = asyncio.create_task(sender())
                        receiver_task = asyncio.create_task(receiver())
                        try:
                            done, _ = await asyncio.wait(
                                [sender_task, receiver_task], return_when=asyncio.FIRST_COMPLETED
                            )
                            if sender_task in done and sender_task.result() == "EOF":
                                # Commit does not close the socket. Keep receiving delayed finals
                                # for a bounded interval, including replies to earlier VAD commits.
                                await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                                try:
                                    await asyncio.wait_for(receiver_task, FINAL_TRANSCRIPT_TIMEOUT_SECONDS)
                                except TimeoutError:
                                    logger.debug("[%s] Final transcript drain finished", booth_id)
                                finally:
                                    await aggregator.handle_clear(booth_id, broadcast_if_empty=False)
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
                    logger.warning(f"[{booth_id}] OpenAI Realtime connection failed ({consecutive_errors}): {e}")
                    if consecutive_errors > 5:
                        logger.error(f"[{booth_id}] OpenAI Realtime connection repeatedly failed. Giving up.")
                        break
                    await asyncio.sleep(2)
        finally:
            await aggregator.close()
