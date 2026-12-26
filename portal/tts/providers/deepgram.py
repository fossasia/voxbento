from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import aclosing

import websockets
from websockets.exceptions import WebSocketException

from portal.config import settings
from portal.tts.constants import get_deepgram_voice_for_language
from portal.tts.providers.base import AudioCallback, TTSProvider
from portal.tts.text_stream import spoken_phrases

logger = logging.getLogger(__name__)

# Sentence boundary regex — split LLM output into sentences for the Speak API.
SENTENCE_BOUNDARY = re.compile(r"([^.?!]+[.?!]+)")
# Upper bound on waiting for Deepgram's "Flushed" reply after the last Speak message.
FLUSH_TIMEOUT_SECONDS = 5.0


class DeepgramTTSProvider(TTSProvider):
    """Deepgram Aura WebSocket TTS provider.

    Preserves the original streaming behaviour: a single Deepgram WebSocket is
    opened per language, translated sentences are streamed to the Speak API as
    soon as they are complete, and PCM audio frames are broadcast as they arrive.
    """

    def __init__(self, api_key: str):
        self.api_key = api_key

    def voice_for(self, voice: str, language_code: str) -> str:
        # The room-level voice field is shared across providers; a value that is
        # not a Deepgram Aura model (e.g. a Supertonic preset like "M1") must be
        # ignored so Deepgram falls back to a valid language-mapped voice.
        return voice if voice.startswith("aura") else get_deepgram_voice_for_language(language_code)

    async def synthesize_stream(
        self,
        *,
        text_chunks: AsyncIterator[str],
        language_code: str,
        voice: str,
        on_audio: AudioCallback,
    ) -> None:
        if settings.streaming_interpretation_enabled:
            try:
                await self._speak_phrases(text_chunks, language_code, voice, on_audio)
            except WebSocketException as exc:
                raise RuntimeError("Deepgram speech socket failed") from exc
            return
        dg_voice = self.voice_for(voice, language_code)
        # Using linear16 at 24000Hz. Can be adjusted based on requirements.
        dg_url = f"wss://api.deepgram.com/v1/speak?model={dg_voice}&encoding=linear16&sample_rate=24000&container=none"

        try:
            # We connect to Deepgram WS first
            async with websockets.connect(
                dg_url, additional_headers={"Authorization": f"Token {self.api_key}"}
            ) as dg_socket:
                # Start a background task to receive audio chunks and broadcast them.
                # It ends at Deepgram's "Flushed" reply: the socket stays open after a
                # flush, so waiting for it to close would hold every segment until the
                # timeout below.
                async def receive_audio():
                    try:
                        async for message in dg_socket:
                            if isinstance(message, bytes):
                                await on_audio(message)
                                continue
                            try:
                                msg_type = json.loads(message).get("type")
                            except (json.JSONDecodeError, AttributeError):
                                continue
                            if msg_type == "Flushed":
                                return
                            if msg_type == "Error":
                                logger.error("[TTS] Deepgram error for lang %s: %s", language_code, message)
                                return
                    except websockets.exceptions.ConnectionClosed:
                        pass

                receive_task = asyncio.create_task(receive_audio())

                # Now stream from LLM and send Speak requests
                buffer = ""
                async for chunk in text_chunks:
                    buffer += chunk

                    # Send complete sentences to Deepgram
                    while True:
                        match = SENTENCE_BOUNDARY.search(buffer)
                        if not match:
                            break

                        sentence = match.group(1).strip()
                        split_idx = match.end()

                        if sentence:
                            await dg_socket.send(json.dumps({"type": "Speak", "text": sentence}))

                        buffer = buffer[split_idx:].lstrip()

                # Send any remaining text
                remaining = buffer.strip()
                if remaining:
                    await dg_socket.send(json.dumps({"type": "Speak", "text": remaining}))

                # Flush to tell Deepgram we are done generating for this segment
                await dg_socket.send(json.dumps({"type": "Flush"}))

                # Deepgram answers the flush with "Flushed" once the last audio frame is
                # sent; the timeout only guards against a reply that never comes.
                try:
                    await asyncio.wait_for(receive_task, timeout=FLUSH_TIMEOUT_SECONDS)
                except asyncio.TimeoutError:
                    logger.warning("[TTS] Deepgram did not confirm the flush for lang %s", language_code)
                await dg_socket.send(json.dumps({"type": "Close"}))

        except (OSError, websockets.exceptions.WebSocketException) as e:
            logger.error("[TTS] Error in Deepgram TTS stream for lang %s: %s", language_code, e)

    async def _speak_phrases(
        self, chunks: AsyncIterator[str], language_code: str, voice: str, on_audio: AudioCallback
    ) -> None:
        """Flush bounded phrases, receiving audio concurrently with later LLM tokens."""
        dg_voice = self.voice_for(voice, language_code)
        url = f"wss://api.deepgram.com/v1/speak?model={dg_voice}&encoding=linear16&sample_rate=24000&container=none"
        async with websockets.connect(url, additional_headers={"Authorization": f"Token {self.api_key}"}) as socket:
            all_flushed = asyncio.Event()
            all_flushed.set()
            slots = asyncio.Semaphore(2)
            pending_flushes = 0

            async def receive() -> None:
                nonlocal pending_flushes
                async for message in socket:
                    if isinstance(message, bytes):
                        await on_audio(message)
                    else:
                        event = json.loads(message)
                        if not isinstance(event, dict):
                            continue
                        if event.get("type") == "Flushed":
                            if pending_flushes == 0:
                                raise RuntimeError("Unexpected Deepgram flush acknowledgement")
                            pending_flushes -= 1
                            slots.release()
                            if pending_flushes == 0:
                                all_flushed.set()
                        elif event.get("type") == "Error":
                            raise RuntimeError("Deepgram rejected streamed speech")
                raise OSError("Deepgram closed before speech completed")

            receiver = asyncio.create_task(receive())

            async def send_phrases() -> None:
                nonlocal pending_flushes
                flushes = 0
                async with aclosing(spoken_phrases(chunks)) as phrases:
                    async for phrase in phrases:
                        # The v1 socket permits 20 flushes per minute. Bound each
                        # segment to that many rather than flushing every tiny clause.
                        if flushes == 19:
                            phrase += "".join([tail async for tail in phrases])
                        if receiver.done():
                            await receiver
                        # Keep at most two phrases in flight, so ingestion can overlap
                        # synthesis without building an unbounded remote speech queue.
                        await asyncio.wait_for(slots.acquire(), FLUSH_TIMEOUT_SECONDS)
                        pending_flushes += 1
                        all_flushed.clear()
                        await socket.send(json.dumps({"type": "Speak", "text": phrase}))
                        await socket.send(json.dumps({"type": "Flush"}))
                        flushes += 1
                await asyncio.wait_for(all_flushed.wait(), FLUSH_TIMEOUT_SECONDS)

            sender = asyncio.create_task(send_phrases())
            try:
                done, _ = await asyncio.wait({receiver, sender}, return_when=asyncio.FIRST_COMPLETED)
                if receiver in done:
                    await receiver
                await sender
                await socket.send(json.dumps({"type": "Close"}))
            finally:
                receiver.cancel()
                sender.cancel()
                await asyncio.gather(receiver, sender, return_exceptions=True)
