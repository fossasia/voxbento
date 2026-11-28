from __future__ import annotations

import asyncio
import dataclasses
import difflib
import json
import logging
import re
from collections.abc import Sequence

import numpy as np
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from portal.globals import get_http_client
from portal.transcription.providers.base import (
    BoothTranscriptionState,
    ProviderConfig,
    TranscriptionProvider,
    is_retryable_transcription_error,
    load_glossary_terms,
    pcm_to_wav,
)
from portal.translations.vocabulary import MAX_KEYTERMS, fit_speech_terms

logger = logging.getLogger(__name__)

# Allow delayed finals after audio EOF without retaining a session indefinitely.
FINAL_TRANSCRIPT_TIMEOUT_SECONDS = 3.0

# Whisper reads at most 224 prompt tokens, and Whisper hosts such as Groq refuse a longer prompt
# (HTTP 400, every chunk). Each Whisper token is at least one byte, so a prompt of at most
# 224 UTF-8 bytes fits in any script without a tokenizer.
MAX_PROMPT_BYTES = 224
PROMPT_PREFIX = "Glossary: "
# What the terms may use once the prefix and the closing "." are in.
PROMPT_TERM_BUDGET = MAX_PROMPT_BYTES - len(PROMPT_PREFIX) - len(".")
# With a prompt, Whisper answers a chunk with no sound with a stock line ("Thank you for
# watching!") that would become a caption, so such a chunk is not sent. A 100 ms frame above
# this level (about -55 dBFS) counts as sound. It is kept this low so a quiet microphone still
# gets captions: at the realtime path's 500, speech at -42 dBFS was dropped entirely. Room noise
# and hum above it are sent, and the checks below keep the plain answer for them.
SILENCE_RMS = 60.0
# The prompt is only meant to fix spellings, but Whisper reads it as words already said: on a chunk
# cut mid-sentence it can drop speech ("The" for "about VoxBento, MediaMTX and Jitsi") or add
# glossary words nobody said. So each spoken chunk is also sent without the prompt, and the prompted
# text is kept only when it matches the plain one this closely apart from spelling. 0.6 was measured
# on six English accents, German, Thai and Spanish: it kept the spelling fixes and dropped most
# invented text.
MIN_AGREEMENT = 0.6
# Whisper can also copy the prompt into an otherwise right caption ("Nuestro ponente es Glossary,
# Jitsi, Arnav Angarkar."), which the agreement check lets through. The prompt's own first word
# marks such a copy.
PROMPT_WORD = PROMPT_PREFIX.rstrip(": ").casefold()


def prompt_term_cost(term: str) -> int:
    # The term's bytes and the ", " before it; the first term has none, so this never undercounts.
    return len(term.encode()) + 2


def glossary_prompt(terms: Sequence[str]) -> str | None:
    """The terms as Whisper's prompt, in the form the live demo uses; None without terms."""
    # Whisper has no limit on the number of terms; the byte budget ends the list long before 100.
    kept = fit_speech_terms(terms, max_terms=MAX_KEYTERMS, budget=PROMPT_TERM_BUDGET, cost=prompt_term_cost)
    return f"{PROMPT_PREFIX}{', '.join(kept)}." if kept else None


def has_speech(pcm: bytes, sample_rate: int) -> bool:
    """Whether any 100 ms of this 16-bit PCM is louder than silence."""
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32)
    if not samples.size:
        return False
    frames = np.array_split(samples, max(1, samples.size // (sample_rate // 10)))
    return max(float(np.sqrt(np.mean(frame * frame))) for frame in frames) >= SILENCE_RMS


def _letters(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold())


def agrees(prompted: str, plain: str) -> bool:
    """Whether the prompted text says what the plain one says, apart from spelling and punctuation."""
    return difflib.SequenceMatcher(None, _letters(prompted), _letters(plain)).ratio() >= MIN_AGREEMENT


def copies_prompt(prompted: str, plain: str) -> bool:
    """Whether the prompted text has the prompt's own words in it that were not said."""
    return prompted.casefold().count(PROMPT_WORD) > plain.casefold().count(PROMPT_WORD)


async def load_prompt(config: ProviderConfig, room_id: int | None) -> str | None:
    """The glossary prompt from the config's terms (the live demo) or else the room's glossary."""
    terms = config.keyterms or await load_glossary_terms(
        room_id, max_terms=MAX_KEYTERMS, budget=PROMPT_TERM_BUDGET, cost=prompt_term_cost
    )
    return glossary_prompt(terms)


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
        if config.prompt and not has_speech(chunk, self.sample_rate):
            return ""
        files = {"file": ("audio.wav", pcm_to_wav(chunk, sample_rate=self.sample_rate), "audio/wav")}
        data = {"model": model_variant, "language": language_code}
        if not config.prompt:
            return await self._transcribe(api_key, files, data)
        prompted, plain = await asyncio.gather(
            self._transcribe_or_error(api_key, files, {**data, "prompt": config.prompt}),
            self._transcribe_or_error(api_key, files, data),
        )
        if isinstance(prompted, Exception):
            if isinstance(plain, Exception):
                raise prompted
            return plain
        if isinstance(plain, Exception) or (agrees(prompted, plain) and not copies_prompt(prompted, plain)):
            return prompted
        logger.debug("OpenAI text with the glossary prompt differs from the plain text; using the plain text")
        return plain

    async def _transcribe_or_error(self, api_key: str, files: dict, data: dict) -> str | Exception:
        # One failed request must not lose the other's caption; cancellation still stops both.
        try:
            return await self._transcribe(api_key, files, data)
        except Exception as e:
            return e

    async def _transcribe(self, api_key: str, files: dict, data: dict) -> str:
        headers = {"Authorization": f"Bearer {api_key}"}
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
        prompt = await load_prompt(config, room_id)
        if prompt:
            logger.info(
                "[%s] OpenAI %s prompted with the glossary (%d bytes)", booth_id, model_variant, len(prompt.encode())
            )
        if model_variant in ("whisper-1", "gpt-4o-transcribe", "gpt-4o-mini-transcribe"):
            # Each chunk is its own request, so the prompt rides on the config to process_chunk. It is
            # always the fitted one: a caller's own prompt (the live demo's) could be over the limit.
            config = dataclasses.replace(config, prompt=prompt)
            await super().run_stream(
                process, language_code, model_variant, config, broadcast_callback, booth_id, room_id
            )
            return
        from portal.transcription.aggregator import CaptionAggregator

        aggregator = CaptionAggregator(broadcast_callback, room_id=room_id)
        api_key = config.get_key()
        if not api_key:
            logger.error("OpenAI API key missing")
            return
        transcription = {"model": model_variant, "language": language_code}
        if prompt:
            transcription["prompt"] = prompt
        url = f"wss://api.openai.com/v1/realtime?model={model_variant}"
        headers = {"Authorization": f"Bearer {api_key}", "OpenAI-Beta": "realtime=v1"}
        consecutive_errors = 0
        while process.returncode is None:
            try:
                import base64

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
                                    "transcription": transcription,
                                }
                            },
                        },
                    }
                    await ws.send(json.dumps(session_update))

                    async def sender():
                        try:
                            silence_frames = 0
                            while True:
                                chunk = await process.stdout.read(4096)
                                if not chunk:
                                    return "EOF"
                                audio_data = np.frombuffer(chunk, dtype=np.int16)
                                rms = np.sqrt(np.mean(np.square(audio_data.astype(np.float32))))
                                if rms < 500.0:
                                    silence_frames += 1
                                else:
                                    silence_frames = 0
                                payload = {
                                    "type": "input_audio_buffer.append",
                                    "audio": base64.b64encode(chunk).decode("utf-8"),
                                }
                                await ws.send(json.dumps(payload))
                                if silence_frames == 12:
                                    await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                                    silence_frames = 0
                        except Exception as e:
                            logger.error(f"[{booth_id}] OpenAI WS sender error: {e}")
                            return "ERROR"

                    async def receiver():
                        try:
                            current_transcription = ""
                            async for msg in ws:
                                data = json.loads(msg)
                                event_type = data.get("type")
                                if event_type == "conversation.item.input_audio_transcription.completed":
                                    transcript = data.get("transcript", "").strip()
                                    if transcript:
                                        await aggregator.handle_final(booth_id, transcript)
                                    current_transcription = ""
                                elif event_type == "conversation.item.input_audio_transcription.delta":
                                    delta = data.get("delta", "")
                                    if delta:
                                        current_transcription += delta
                                        await aggregator.handle_partial(booth_id, current_transcription)
                                elif event_type == "input_audio_buffer.speech_stopped":
                                    if current_transcription:
                                        await aggregator.handle_clear(booth_id)
                                    current_transcription = ""
                        except Exception as e:
                            logger.error(f"[{booth_id}] OpenAI WS receiver error: {e}")
                            return "ERROR"

                    sender_task = asyncio.create_task(sender())
                    receiver_task = asyncio.create_task(receiver())
                    try:
                        done, _ = await asyncio.wait([sender_task, receiver_task], return_when=asyncio.FIRST_COMPLETED)
                        if sender_task in done and sender_task.result() == "EOF":
                            # Commit does not close the socket. Keep receiving delayed finals
                            # for a bounded interval, including replies to earlier VAD commits.
                            await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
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
                logger.warning(f"[{booth_id}] OpenAI Realtime connection failed ({consecutive_errors}): {e}")
                if consecutive_errors > 5:
                    logger.error(f"[{booth_id}] OpenAI Realtime connection repeatedly failed. Giving up.")
                    break
                await asyncio.sleep(2)
