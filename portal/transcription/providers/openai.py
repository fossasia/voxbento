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
from portal.transcription.constants import RETIRED_OPENAI_REALTIME_MODELS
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

# A transcription session is opened by intent; the model goes in the session update, not the URL.
REALTIME_TRANSCRIPTION_URL = "wss://api.openai.com/v1/realtime?intent=transcription"

# These take the expected languages as a list and reject the singular `language` alongside it.
LANGUAGES_LIST_MODELS = frozenset({"gpt-live-transcribe"})

# OpenAI gives whisper-1 prompts a 224-token limit and doesn't say what happens past it (other
# Whisper servers refuse the whole request). Each Whisper token is at least one byte, so a prompt
# of at most 224 UTF-8 bytes fits in any script without a tokenizer.
MAX_PROMPT_BYTES = 224
PROMPT_PREFIX = "Glossary: "
# What the terms may use once the prefix and the closing "." are in.
PROMPT_TERM_BUDGET = MAX_PROMPT_BYTES - len(PROMPT_PREFIX) - len(".")
# With a prompt, Whisper answers a chunk with no sound with a stock line ("Thank you for
# watching!") that would become a caption, so such a chunk is not sent. A 100 ms frame above
# this level (about -55 dBFS) counts as sound. It is kept this low so a quiet microphone still
# gets captions: at the realtime path's 500, speech at -42 dBFS was dropped entirely. Room noise
# and hum above it are sent, and the plain answer decides what was said in them.
SILENCE_RMS = 60.0
# The prompt is only meant to fix spellings, but Whisper reads it as words already said. On real
# speech cut into 3 s chunks it finishes sentences nobody finished ("... 1.3 million, we're going to
# be able to do that."), drops speech ("The" for "about VoxBento, MediaMTX and Jitsi") and copies the
# glossary in. So each spoken chunk is also sent without the prompt, and the caption is the plain
# text with only the glossary terms taken from the prompted one: a term replaces the plain words it
# lines up with when their letters are this alike, and they are at most this many words longer.
# On two real earnings calls with whisper-1 this had no more word errors than no prompt, and added no
# glossary word that the plain text didn't already have.
MIN_TERM_LIKENESS = 0.6
MAX_EXTRA_WORDS = 2
# A split or joined name keeps about as many letters as the term: "summit" is not "Summit Hall".
MIN_SPLIT_LENGTH = 0.75
# A chunk waits for the slower of its two answers, and the 3 s chunks queue up behind it: on a slow
# Whisper host the worker started dropping audio. So the prompted answer gets this long after the
# plain one, and the plain text is the caption without it.
PROMPTED_GRACE_SECONDS = 1.0
# Chinese, Japanese and Thai don't put spaces between words, so each of their letters is a word here
# (a Thai letter with its vowel and tone marks); otherwise a term inside a sentence could never be found.
_UNSPACED = "\u0e00-\u0e7f\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff"
# Those letters, Latin words, runs of other scripts and numbers.
_TOKEN = re.compile(
    r"[\u0e01-\u0e30\u0e32\u0e33\u0e40-\u0e46][\u0e31\u0e34-\u0e3a\u0e47-\u0e4e]*"
    r"|[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]"
    rf"|[A-Za-z]+|[^\W\d_A-Za-z{_UNSPACED}]+|\d+"
)

# A symbol a term can end in, like the + of C++ or the # of C#. Punctuation and separators such
# as - and / are left out, so the text around a term stays.
_SYMBOL = r"[+#*]"


def prompt_term_cost(term: str) -> int:
    # The term's bytes and the ", " before it; the first term has none, so this never undercounts.
    return len(term.encode()) + 2


def prompt_terms(terms: Sequence[str]) -> list[str]:
    """The terms that fit in Whisper's prompt, most important first."""
    # Whisper has no limit on the number of terms; the byte budget ends the list long before 100.
    return fit_speech_terms(terms, max_terms=MAX_KEYTERMS, budget=PROMPT_TERM_BUDGET, cost=prompt_term_cost)


def glossary_prompt(terms: Sequence[str]) -> str | None:
    """The terms as Whisper's prompt, in the form the live demo uses; None without terms."""
    kept = prompt_terms(terms)
    return f"{PROMPT_PREFIX}{', '.join(kept)}." if kept else None


def has_speech(pcm: bytes, sample_rate: int) -> bool:
    """Whether any 100 ms of this 16-bit PCM is louder than silence."""
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float64)
    if not samples.size:
        return False
    # Every 100 ms stretch, wherever it starts, so a word at the end of a short chunk isn't averaged away.
    window = min(sample_rate // 10, samples.size)
    energy = np.concatenate(([0.0], np.cumsum(samples * samples)))
    return float(np.sqrt(np.max(energy[window:] - energy[:-window]) / window)) >= SILENCE_RMS


def _letters(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold())


def _cased_letters(text: str) -> str:
    return re.sub(r"[\W_]+", "", text)


def _words(text: str) -> list[re.Match[str]]:
    return [m for m in _TOKEN.finditer(text) if _letters(m.group())]


def _ends(term: str) -> tuple[int, int]:
    """How many symbols the term has before its first word and after its last, like the ++ of C++."""
    term_words = _words(term)
    return term_words[0].start(), len(term) - term_words[-1].end()


def _span(text: str, words: list[re.Match[str]], a: int, b: int, terms: Sequence[str]) -> tuple[int, int, str | None]:
    """Where words ``a`` to ``b`` are in the text and the first of ``terms`` written there.

    A term with symbols at its ends, like C++, only counts when the symbols are there too, and the
    span then takes them in. Such terms are tried first and the longest first, so a glossary with C,
    C+ and C++ finds C++.
    """
    start, end = words[a].start(), words[b - 1].end()
    for term in sorted(terms, key=lambda term: (not any(_ends(term)), -len(term))):
        lead, trail = _ends(term)
        if not (lead or trail):
            return start, end, term
        if start >= lead and text[start - lead : end + trail].casefold() == term.casefold():
            return start - lead, end + trail, term
    return start, end, None


def _capital_inside(word: str) -> bool:
    """Written like a name, not a word: a capital after the first letter, as in MediaMTS but not EVENT."""
    return not word.isupper() and word[1:] != word[1:].lower()


def _heard_as_term(span: str, term_keys: list[str]) -> bool:
    """Whether the plain text's ``span`` looks like a mishearing of the term rather than other words.

    The prompt pulls Whisper toward the terms, so the prompted text alone can't overrule what the
    plain text heard: "event" stays when the prompted text says "Eventyay". The plain words count as
    the term when they are its letters written another way, when Whisper split or joined a name it
    didn't know ("event yeah"), or when each word that isn't the term's is written like a name: with
    a capital inside ("MediaMTS"), or, next to a word of the term, capitalized ("Hong Phuc Dong") or
    joined to it ("suci.ai"). Each word must also be mostly the term's letters, so a split doesn't
    take a real word next to it: "event today" is not "Eventyay". A number is never misheard as
    another one, so "Room 102" stays with 101 in the glossary.
    """
    words = [m.group() for m in _words(span)]
    keys = [_letters(word) for word in words]
    joined, term_key = "".join(keys), "".join(term_keys)
    if joined == term_key:
        return True
    if re.sub(r"\D", "", joined) != re.sub(r"\D", "", term_key):
        return False
    taken = [False] * len(joined)
    for block in difflib.SequenceMatcher(None, joined, term_key, autojunk=False).get_matching_blocks():
        taken[block.a : block.a + block.size] = [True] * block.size
    at = 0
    for key in keys:
        if 2 * sum(taken[at : at + len(key)]) < len(key):
            return False
        at += len(key)
    if len(keys) != len(term_keys):
        # Split or joined, the plain text still holds about as many letters as the term.
        return min(len(joined), len(term_key)) >= MIN_SPLIT_LENGTH * max(len(joined), len(term_key))
    # One shared ordinary word isn't enough: "red cat" is not "Red Hat".
    next_to_term = any(key == term for key, term in zip(keys, term_keys))
    one_name = len(words) > 1 and not re.search(r"\s", span)
    return all(
        _capital_inside(word) or (next_to_term and (one_name or (word[0].isupper() and not word.isupper())))
        for word, key, term in zip(words, keys, term_keys)
        if key != term
    )


def with_glossary_terms(prompted: str, plain: str, terms: Sequence[str]) -> str:
    """The plain text, with each glossary term of the prompted text in place of the plain words that stand for it.

    What the plain text heard where the prompted text wrote the term, and what the caption gets
    (``test_the_rules_for_a_swap`` checks each row; the words around the term never change):

    ==============  ==============  ==============  =============================================
    Plain text      Term            Caption         Why
    ==============  ==============  ==============  =============================================
    voxbento        VoxBento        VoxBento        the term's letters
    Vox Bento       VoxBento        VoxBento        the term split
    event yeah      Eventyay        Eventyay        the term split
    Parnavangarkar  Arnav Angarkar  Arnav Angarkar  the term run together
    MediaMTS        MediaMTX        MediaMTX        a capital inside, like a name
    Hong Phuc Dong  Hong Phuc Dang  Hong Phuc Dang  capitalized, next to words of the term
    suci.ai         SUSI.AI         SUSI.AI         joined to a word of the term
    us              US              US              the prompted text wrote the capitals
    open a          OpenAI          OpenAI          known limit: it reads like the term split
    event           Eventyay        event           an ordinary word, heard whole
    EVENT           Eventyay        EVENT           capitals alone are no sign of a name
    event today     Eventyay        event today     "today" isn't the term's letters
    summit          Summit Hall     summit          too few of the term's letters
    red cat         Red Hat         red cat         one shared ordinary word isn't enough
    102             101             102             a number is never changed
    rust            Rust            rust            a term written like a word only changes case
    ==============  ==============  ==============  =============================================
    """
    wanted = {_letters(term) for term in terms} - {""}
    # Words only: punctuation would line up by itself and pull the words out of place.
    p, q = _words(prompted), _words(plain)
    if not wanted or not q:
        return plain.strip()
    pk, qk = [_letters(m.group()) for m in p], [_letters(m.group()) for m in q]
    longest = max(len(_words(term)) for term in terms)
    # The plain tokens each prompted token lines up with.
    lines_up = [(0, 0)] * len(p)
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, qk, pk, autojunk=False).get_opcodes():
        for j in range(j1, j2):
            lines_up[j] = (i1 + j - j1, i1 + j - j1 + 1) if tag == "equal" else (i1, i2)
    swaps = []
    j = 0
    while j < len(p):
        size = next(
            (n for n in range(min(longest, len(p) - j), 0, -1) if "".join(pk[j : j + n]) in wanted),
            0,
        )
        if not size:
            j += 1
            continue
        term_key = "".join(pk[j : j + size])
        most_words = size + MAX_EXTRA_WORDS
        lo, hi = lines_up[j][0], lines_up[j + size - 1][1]
        if re.fullmatch(f"[{_UNSPACED}]+", term_key):
            # Letter by letter the alignment is exact, and a shorter run would score higher by leaving
            # out the misheard letter, so the term takes the plain letters it lines up with.
            runs = [(lo, hi)] if lo < hi <= lo + most_words else []
        else:
            runs = [
                (a, b)
                for a in range(lo, hi)
                for b in range(a + 1, hi + 1)
                if b - a <= most_words and _heard_as_term(plain[q[a].start() : q[b - 1].end()], pk[j : j + size])
            ]
        # The run of plain words that looks most like the term.
        best = max(
            ((difflib.SequenceMatcher(None, "".join(qk[a:b]), term_key).ratio(), a, b) for a, b in runs),
            default=None,
        )
        same_key = [term for term in terms if _letters(term) == term_key]
        # The glossary's own spelling: Whisper can write the term in another case.
        written_start, written_end, spelling = _span(prompted, p, j, j + size, same_key)
        if spelling and best and best[2] - best[1] == size and "".join(qk[best[1] : best[2]]) == term_key:
            # The plain text has the term's words, so only a case the prompted text wrote itself is
            # evidence: with US in the glossary, "for us" in both texts stays "for us". A term written
            # like a word, such as Rust or Go, never only changes case: "the pipes rust" stays.
            heard = _cased_letters(plain[q[best[1]].start() : q[best[2] - 1].end()])
            if _cased_letters(prompted[written_start:written_end]) != _cased_letters(spelling) or (
                heard != _cased_letters(spelling) and not (spelling.isupper() or _capital_inside(spelling))
            ):
                j += size
                continue
        if spelling and best and best[0] >= MIN_TERM_LIKENESS:
            plain_start, plain_end, found = _span(plain, q, best[1], best[2], same_key)
            if found and found != spelling and any(_ends(found)):
                # The plain text already has another glossary term here, like C# for C++, heard without the prompt.
                j += size
                continue
            # Symbols the plain text put where the term has its own, like the # of C#, are replaced with
            # the term, or C# would become C++#. Punctuation around it stays.
            lead, trail = _ends(spelling) if found != spelling else (0, 0)
            if lead:
                plain_start -= len(re.search(f"{_SYMBOL}*$", plain[:plain_start]).group())
            if trail:
                plain_end += re.match(f"{_SYMBOL}*", plain[plain_end:]).end()
            if plain[plain_start:plain_end] != spelling:
                swaps.append((plain_start, plain_end, spelling))
        j += size
    out, at = [], 0
    for start, end, text in sorted(swaps):
        if start < at:
            continue
        out += [plain[at:start], text]
        at = end
    out.append(plain[at:])
    return "".join(out).strip()


async def load_prompt_terms(config: ProviderConfig, room_id: int | None) -> list[str]:
    """The prompt's terms from the config (the live demo), the worker's glossary snapshot, or else the room's glossary."""
    if config.keyterms:
        return prompt_terms(config.keyterms)
    if config.vocabulary is not None:
        return prompt_terms(config.vocabulary.keyterms)
    return prompt_terms(
        await load_glossary_terms(room_id, max_terms=MAX_KEYTERMS, budget=PROMPT_TERM_BUDGET, cost=prompt_term_cost)
    )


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
        prompted_call = asyncio.ensure_future(self._transcribe(api_key, files, {**data, "prompt": config.prompt}))
        try:
            # The prompted text alone can hold words nobody said, so a failed plain request fails the
            # chunk as it does without a glossary, and the worker counts it.
            plain = await self._transcribe(api_key, files, data)
            try:
                prompted = await asyncio.wait_for(prompted_call, PROMPTED_GRACE_SECONDS)
            except TimeoutError:
                logger.debug("OpenAI text with the glossary prompt is late; using the plain text")
                return plain
            except Exception:
                # Already logged by _transcribe; the plain text is the caption, as without a glossary.
                return plain
        finally:
            prompted_call.cancel()
            await asyncio.gather(prompted_call, return_exceptions=True)
        return with_glossary_terms(prompted, plain, config.keyterms)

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
        if model_variant in ("whisper-1", "gpt-4o-transcribe", "gpt-4o-mini-transcribe"):
            terms = await load_prompt_terms(config, room_id)
            prompt = glossary_prompt(terms)
            if prompt:
                logger.info(
                    "[%s] OpenAI %s prompted with the glossary (%d bytes)",
                    booth_id,
                    model_variant,
                    len(prompt.encode()),
                )
            # Each chunk is its own request, so the prompt and its terms ride on the config to process_chunk.
            # They are always the fitted ones: a caller's own prompt (the live demo's) could be over the limit.
            config = dataclasses.replace(config, prompt=prompt, keyterms=tuple(terms))
            await super().run_stream(
                process, language_code, model_variant, config, broadcast_callback, booth_id, room_id
            )
            return
        from portal.transcription.aggregator import CaptionAggregator

        aggregator = CaptionAggregator(broadcast_callback, room_id=room_id, vocabulary=config.vocabulary)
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
                        done, _ = await asyncio.wait([sender_task, receiver_task], return_when=asyncio.FIRST_COMPLETED)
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
