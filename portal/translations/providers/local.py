from __future__ import annotations

import asyncio
import gc
import logging
import os
import threading
import time
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import ctranslate2
    from transformers import PreTrainedTokenizer, PreTrainedTokenizerFast

import pycountry
from huggingface_hub.utils import LocalEntryNotFoundError
from tqdm.auto import tqdm

from portal.config import settings
from portal.translations.constants import TranslationProviderEnum
from portal.translations.engine import (
    EngineKind,
    Language,
    TranslationContext,
    TranslationEngine,
    TranslationRows,
    translate_each,
)
from portal.translations.model_languages import fixed_language_model
from portal.translations.providers.base import TranslationProvider
from portal.translations.registry import LanguageTagging, get_translation_model
from portal.translations.vocabulary import protect_terms, restore_terms

logger = logging.getLogger(__name__)

_download_progress = {}
_progress_lock = threading.Lock()


class ModelDownloadTqdm(tqdm):
    def update(self, n=1):
        """Update download progress percentage for tqdm callbacks."""
        super().update(n)
        if hasattr(self, "total") and self.total is not None and self.total > 10 * 1024 * 1024:
            model_size = getattr(self, "_custom_model_id", "nllb-200-distilled-600M")
            with _progress_lock:
                if model_size not in _download_progress:
                    _download_progress[model_size] = {"n": 0, "total": 0, "rate": 0, "status": "downloading"}

                if self.total >= _download_progress[model_size].get("total", 0):
                    _download_progress[model_size]["n"] = self.n
                    _download_progress[model_size]["total"] = self.total
                    _download_progress[model_size]["rate"] = self.format_dict.get("rate", 0)
                    _download_progress[model_size]["status"] = "downloading"


def _hf_source(model_size: str) -> tuple[str, str]:
    """The Hugging Face repository and revision to load ``model_size`` from.

    A registered model comes from its pinned revision. Any other name is used as the
    repository itself, as before the registry.
    """
    entry = get_translation_model(model_size)
    if entry:
        return entry.hf_repo, entry.hf_revision
    return model_size, "main"


#: Names historically accepted for languages whose official or pycountry name differs.
_LEGACY_LANGUAGE_NAMES: Mapping[str, str] = MappingProxyType(
    {
        "Greek, Modern (1453-)": "el",
        "Greek": "el",
    }
)


def _engine_code(model_size: str, language_code: str, language_name: str) -> str | None:
    """The code ``model_size`` uses for a language, looked up by ISO 639-1 code.

    A model without a registry entry (an operator's own NLLB build, loaded from a path) uses
    the NLLB-200 language codes. A caller that has only the English name gets it resolved
    to its ISO code first; the name may also be the ISO code itself.
    """
    entry = fixed_language_model(TranslationProviderEnum.LOCAL.value, model_size)
    for code in (language_code, language_name):
        engine_code = entry.engine_code(code) if code else None
        if engine_code:
            return engine_code
    iso_code = _LEGACY_LANGUAGE_NAMES.get(language_name)
    if not iso_code and language_name:
        record = pycountry.languages.get(name=language_name)
        iso_code = getattr(record, "alpha_2", None)
    return entry.engine_code(iso_code) if iso_code else None


def trigger_download(model_size: str):
    """Trigger manual download of a translation model repository in the background."""
    logger.info(f"Triggering manual download for {model_size}")

    class ScopedTqdm(ModelDownloadTqdm):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._custom_model_id = model_size

    with _progress_lock:
        # Checked and set under the lock, so a second request for the same model starts no second download.
        if _download_progress.get(model_size, {}).get("status") == "downloading":
            return
        _download_progress[model_size] = {"n": 0, "total": 100, "rate": 0, "status": "downloading"}

    try:
        from huggingface_hub import snapshot_download

        hf_repo_id, rev = _hf_source(model_size)

        snapshot_download(repo_id=hf_repo_id, revision=rev, tqdm_class=ScopedTqdm)
        with _progress_lock:
            _download_progress[model_size]["status"] = "completed"
    except Exception as e:
        logger.error(f"Failed manual download: {e}")
        with _progress_lock:
            _download_progress[model_size]["status"] = "error"


def get_download_progress(model_size: str):
    """Return download/cache status; cache misses are normal, other probe failures warn."""
    with _progress_lock:
        prog = _download_progress.get(model_size)
        if prog:
            return dict(prog)

    # An operator's own build loaded from a folder is already on the server, as get_model_and_tokenizer treats it.
    if os.path.exists(model_size):
        return {"status": "completed", "n": 1, "total": 1, "rate": 0}

    # If not in active download, check if it exists on disk
    try:
        from huggingface_hub import snapshot_download

        hf_repo_id, rev = _hf_source(model_size)

        snapshot_download(repo_id=hf_repo_id, revision=rev, local_files_only=True)
        return {"status": "completed", "n": 1, "total": 1, "rate": 0}
    except LocalEntryNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("Local model cache lookup failed (%s); download status unavailable", type(exc).__name__)
        return {}


@dataclass
class ModelEntry:
    model: ctranslate2.Translator
    tokenizer: PreTrainedTokenizer | PreTrainedTokenizerFast
    last_used: float
    device: str = "cpu"
    model_path: str = ""


#: Translations one loaded model runs at once. Each model's scheduler sends no more than this (#1188).
CT2_INTER_THREADS = 1

_loaded_models: dict[str, ModelEntry] = {}
_active_translations_per_model: dict[str, int] = {}
_refusal_logged: dict[str, float] = {}
_cpu_fallback_models: set[str] = set()
_model_lock = threading.Lock()
_load_lock = threading.Lock()
REFUSAL_LOG_SECS = 300.0


def increment_model_ref(model_size: str):
    with _model_lock:
        _active_translations_per_model[model_size] = _active_translations_per_model.get(model_size, 0) + 1


def decrement_model_ref(model_size: str):
    with _model_lock:
        if _active_translations_per_model.get(model_size, 0) <= 0:
            logger.warning(f"Reference count underflow for {model_size}! This indicates a bug in tracking.")
            _active_translations_per_model[model_size] = 0
        else:
            _active_translations_per_model[model_size] -= 1


def is_model_loaded(model_size: str) -> bool:
    """Whether ``model_size`` is in memory now (idle models are evicted after an hour)."""
    with _model_lock:
        return model_size in _loaded_models


def loaded_model_ids() -> list[str]:
    with _model_lock:
        return sorted(_loaded_models)


class ModelMemoryBudgetError(RuntimeError):
    """A local translation model cannot be loaded without exceeding the configured memory budget."""


def log_refused_load(model_size: str, error: ModelMemoryBudgetError) -> None:
    """Log a budget-refused load as an error once per ``REFUSAL_LOG_SECS`` per model; repeats go to debug."""
    now = time.monotonic()
    with _model_lock:
        last = _refusal_logged.get(model_size)
        first = last is None or now - last >= REFUSAL_LOG_SECS
        if first:
            _refusal_logged[model_size] = now
    if first:
        logger.error("[CT2] Cannot load model %s: %s (repeats are logged at debug)", model_size, error)
    else:
        logger.debug("[CT2] Cannot load model %s: %s", model_size, error)


def model_memory_mb(model_size: str) -> int:
    """Estimated memory a model takes from its registry entry, or 0 for an unregistered build."""
    entry = get_translation_model(model_size)
    return entry.approx_ram_mb if entry else 0


def make_room_for(model_size: str, *, evict: bool = True) -> None:
    """Evict least-recently-used idle models until ``model_size`` fits in the memory budget, or refuse.

    With ``evict=False``, only checks whether ``model_size`` can fit without evicting anything yet,
    so a missing download or failed tokenizer load never evicts loaded idle models.

    Models currently translating (active references > 0) are never evicted, and nothing is evicted
    when freeing every idle model would still not fit ``model_size``. Must not be called while
    holding ``_model_lock``.
    """
    budget = settings.local_translation_memory_mb
    needed = model_memory_mb(model_size)
    if budget <= 0 or needed <= 0:
        return
    if needed > budget:
        raise ModelMemoryBudgetError(
            f"{model_size} needs about {needed} MB, more than the {budget} MB LOCAL_TRANSLATION_MEMORY_MB budget"
        )

    with _model_lock:
        if model_size in _loaded_models:
            return
        used = sum(model_memory_mb(loaded) for loaded in _loaded_models)
        idle_oldest_first = sorted(
            (
                name
                for name in _loaded_models
                if _active_translations_per_model.get(name, 0) == 0 and model_memory_mb(name) > 0
            ),
            key=lambda name: _loaded_models[name].last_used,
        )
        to_evict: list[str] = []
        for name in idle_oldest_first:
            if used + needed <= budget:
                break
            used -= model_memory_mb(name)
            to_evict.append(name)
        if used + needed > budget:
            raise ModelMemoryBudgetError(
                f"Not enough memory to load {model_size} (about {needed} MB): models in use take about "
                f"{used} MB of the {budget} MB LOCAL_TRANSLATION_MEMORY_MB budget"
            )
        if not evict:
            return
        for name in to_evict:
            logger.info("Evicting idle translation model %s to make room for %s", name, model_size)
            del _loaded_models[name]
    if to_evict:
        gc.collect()


def _resolve_local_model_path(model_size: str) -> str:
    if os.path.exists(model_size):
        return model_size
    from huggingface_hub import snapshot_download

    # Only an Admin downloads a model (#1191), so a room translating never fetches one.
    hf_repo_id, rev = _hf_source(model_size)
    return snapshot_download(repo_id=hf_repo_id, revision=rev, local_files_only=True)


def _create_translator(
    model_size: str,
    local_model_path: str,
    *,
    force_cpu: bool = False,
) -> tuple[ctranslate2.Translator, str]:
    import ctranslate2

    cpu_count = os.cpu_count() or 4
    intra_threads = min(cpu_count, 2)
    with _model_lock:
        prefer_cpu = force_cpu or model_size in _cpu_fallback_models
    use_cuda = False
    if not prefer_cpu:
        try:
            use_cuda = ctranslate2.get_cuda_device_count() > 0
        except (RuntimeError, OSError) as exc:
            logger.warning("CUDA device check failed for %s, falling back to CPU: %s", model_size, exc)
    devices: tuple[str, ...] = ("cuda", "cpu") if use_cuda else ("cpu",)
    for device in devices:
        try:
            translator = ctranslate2.Translator(
                local_model_path,
                device=device,
                # Keep int8 on CPU as before; on CUDA let CTranslate2 choose the fastest type the GPU supports.
                compute_type="int8" if device == "cpu" else "auto",
                inter_threads=CT2_INTER_THREADS,
                intra_threads=intra_threads,
            )
            logger.info("Loaded translation model %s on %s", model_size, device)
            return translator, device
        except (RuntimeError, ValueError, OSError) as exc:
            if device == "cpu":
                raise
            with _model_lock:
                _cpu_fallback_models.add(model_size)
            logger.warning(
                "Could not load translation model %s on CUDA, falling back to CPU: %s",
                model_size,
                exc,
            )
    raise RuntimeError(f"No inference device available for {model_size}")


def get_model_and_tokenizer(model_size: str):
    """Load or retrieve the cached CTranslate2 generator and tokenizer for a local model."""
    with _model_lock:
        if model_size in _loaded_models:
            _loaded_models[model_size].last_used = time.time()
            return _loaded_models[model_size].model, _loaded_models[model_size].tokenizer

    with _load_lock:
        # Double-check inside the load lock
        with _model_lock:
            if model_size in _loaded_models:
                _loaded_models[model_size].last_used = time.time()
                return _loaded_models[model_size].model, _loaded_models[model_size].tokenizer

        # Refuse early when the model cannot fit, without evicting idle models before files/tokenizer load.
        make_room_for(model_size, evict=False)

        logger.info("Loading translation model: %s", model_size)
        import transformers

        local_model_path = _resolve_local_model_path(model_size)

        entry = get_translation_model(model_size)
        if entry and entry.tokenizer_type:
            tokenizer_options = {"tokenizer_type": entry.tokenizer_type}
        else:
            tokenizer_options = {"src_lang": "eng_Latn"}
        tokenizer = transformers.AutoTokenizer.from_pretrained(local_model_path, revision="main", **tokenizer_options)  # nosec

        # Evict idle LRU models only now that the files and tokenizer are ready.
        make_room_for(model_size, evict=True)
        model, device = _create_translator(model_size, local_model_path)

        with _model_lock:
            _loaded_models[model_size] = ModelEntry(
                model=model,
                tokenizer=tokenizer,
                last_used=time.time(),
                device=device,
                model_path=local_model_path,
            )
            _refusal_logged.pop(model_size, None)
            return _loaded_models[model_size].model, _loaded_models[model_size].tokenizer


def _reload_on_cpu(model_size: str, failed_model: ctranslate2.Translator) -> ctranslate2.Translator:
    """Replace a CUDA-loaded model with a CPU instance after a runtime CUDA failure."""
    with _load_lock:
        with _model_lock:
            entry = _loaded_models.get(model_size)
            if entry is not None and entry.model is not failed_model and entry.device == "cpu":
                entry.last_used = time.time()
                return entry.model
            _cpu_fallback_models.add(model_size)
            local_model_path = entry.model_path if entry and entry.model_path else ""
            tokenizer = entry.tokenizer if entry else None

        if not local_model_path:
            local_model_path = _resolve_local_model_path(model_size)
        if tokenizer is None:
            import transformers

            reg_entry = get_translation_model(model_size)
            tokenizer_options = (
                {"tokenizer_type": reg_entry.tokenizer_type}
                if reg_entry and reg_entry.tokenizer_type
                else {"src_lang": "eng_Latn"}
            )
            tokenizer = transformers.AutoTokenizer.from_pretrained(
                local_model_path, revision="main", **tokenizer_options
            )  # nosec

        make_room_for(model_size, evict=True)
        cpu_model, _ = _create_translator(model_size, local_model_path, force_cpu=True)
        with _model_lock:
            _loaded_models[model_size] = ModelEntry(
                model=cpu_model,
                tokenizer=tokenizer,
                last_used=time.time(),
                device="cpu",
                model_path=local_model_path,
            )
    gc.collect()
    return cpu_model


def _translate_ct2(model_size: str, model: ctranslate2.Translator, sources: Sequence[Sequence[str]], **options):
    """Run ``model.translate_batch``, falling back to CPU once if a CUDA translator fails at runtime."""
    try:
        return model.translate_batch(sources, **options)
    except RuntimeError as exc:
        with _model_lock:
            entry = _loaded_models.get(model_size)
            on_cuda = entry is not None and entry.model is model and entry.device == "cuda"
        if not on_cuda:
            raise
        logger.warning(
            "CUDA inference failed for translation model %s, reloading on CPU: %s",
            model_size,
            exc,
        )
        cpu_model = _reload_on_cpu(model_size, model)
        return cpu_model.translate_batch(sources, **options)


async def eviction_loop():
    while True:
        await asyncio.sleep(60 * 15)  # Check every 15 minutes
        now = time.time()
        to_delete = []
        with _model_lock:
            for size, entry in _loaded_models.items():
                refs = _active_translations_per_model.get(size, 0)
                if refs == 0 and (now - entry.last_used) > 3600:  # 1 hour idle
                    to_delete.append(size)
            for size in to_delete:
                logger.info(f"Evicting idle NLLB model: {size}")
                del _loaded_models[size]
        if to_delete:
            gc.collect()


_eviction_task = None


def start_eviction_loop():
    global _eviction_task
    if _eviction_task is None:
        try:
            loop = asyncio.get_running_loop()
            _eviction_task = loop.create_task(eviction_loop())
        except RuntimeError:
            pass


async def _in_thread(func, /, *args):
    """Run blocking inference in a thread and return its result.

    A thread cannot be stopped, so when the caller is cancelled (say by a timeout) this waits
    for the thread to finish before passing the cancellation on. The call then ends only when
    the model is free again, which keeps the scheduler's slot taken until then (#1188).
    """
    work = asyncio.ensure_future(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # A second cancel while waiting here (shutdown, or a caller cancelling again) interrupts
        # the wait: the call then ends, and its slot is freed, while the thread still runs. That
        # is acceptable at shutdown, the only place it is expected.
        await asyncio.wait([work])
        raise


def _translate_with_target_tag(model, tokenizer, text: str, target_tag: str, model_size: str = "") -> str:
    """Translate with a model that reads a ``<2xx>`` target tag in front of the text (MADLAD-400).

    The model detects the source language itself, so only the target is named.
    """
    source = tokenizer.convert_ids_to_tokens(tokenizer.encode(f"{target_tag} {text}"))
    results = _translate_ct2(model_size, model, [source], beam_size=1, max_decoding_length=256)
    if not results or not results[0].hypotheses:
        return ""
    target = tokenizer.convert_tokens_to_ids(results[0].hypotheses[0])
    return tokenizer.decode(target, skip_special_tokens=True).strip()


class LocalProvider(TranslationProvider, TranslationEngine):
    """NLLB and M2M100 through CTranslate2, in the portal process."""

    kind = EngineKind.CT2_SEQ2SEQ
    #: Each loaded model runs ``CT2_INTER_THREADS`` translations at a time. Several models can be
    #: loaded at once, so the worker gives each model its own scheduler with this limit.
    max_concurrency = CT2_INTER_THREADS

    #: Set once the operator has been told the interpretation settings do not apply here.
    _warned_unsupported_settings = False

    def __init__(self):
        start_eviction_loop()

    async def translate_batch(
        self,
        source: Language,
        targets: Sequence[Language],
        texts: Sequence[str],
        context: TranslationContext,
        *,
        model: str,
        api_key: str | None = None,
    ) -> TranslationRows:
        """Translate the text/target grid in one CT2 batch, preserving row and column order.

        Glossary placeholders are target-specific. Only cells that lose a placeholder are
        retried, together in a second batch, before anything reaches a listener.
        """
        entry = get_translation_model(model)
        if entry is None or not entry.supports_multi_target_batch or len(texts) * len(targets) <= 1:
            return await self._translate_each(source, targets, texts, context, model=model, api_key=api_key)
        rows: TranslationRows = [[None for _ in targets] for _ in texts]
        if not texts or not targets:
            return rows
        if not settings.local_translation_allows(model) and model != settings.live_demo_translation_model:
            logger.error("[CT2] Model %r is not offered on this server", model)
            return rows
        self._warn_prompt_settings(context.persona, context.style)
        source_token = _engine_code(model, source.code, source.name)
        if not source_token and entry.language_tagging is not LanguageTagging.TARGET_TAG:
            return rows
        cells = []
        for row, text in enumerate(texts):
            for col, target in enumerate(targets):
                target_token = _engine_code(model, target.code, target.name)
                if target_token:
                    protected = protect_terms(text, context.vocabulary_for(target))
                    cells.append((row, col, target_token, protected))
        if not cells:
            return rows
        values = await _in_thread(
            self._run_batch_inference,
            [(segment.text, token) for _, _, token, segment in cells],
            source_token or "",
            model,
        )
        retry = []
        for (row, col, token, protected), translated in zip(cells, values, strict=True):
            if translated is not None and protected.target_terms:
                restored = restore_terms(translated, protected)
                if restored is None:
                    retry.append((row, col, token))
                    continue
                translated = restored
            rows[row][col] = translated
        if retry:
            values = await _in_thread(
                self._run_batch_inference,
                [(texts[row], token) for row, _, token in retry],
                source_token or "",
                model,
            )
            for (row, col, _), translated in zip(retry, values, strict=True):
                rows[row][col] = translated
        return rows

    async def _translate_each(
        self,
        source: Language,
        targets: Sequence[Language],
        texts: Sequence[str],
        context: TranslationContext,
        *,
        model: str,
        api_key: str | None,
    ) -> TranslationRows:
        def translate_one(text: str, target: Language) -> Awaitable[str | None]:
            """Translate one text into one target language using the local engine."""
            return self.translate(
                provider_name=TranslationProviderEnum.LOCAL.value,
                text=text,
                target_lang_name=target.name,
                target_lang_code=target.code,
                source_lang_name=source.name,
                source_lang_code=source.code,
                model=model,
                api_key=api_key,
                persona=context.persona,
                style=context.style,
                vocabulary_entries=context.vocabulary_for(target),
            )

        return await translate_each(translate_one, targets, texts)

    def _run_batch_inference(
        self, cells: Sequence[tuple[str, str]], source_token: str, model_size: str
    ) -> list[str | None]:
        values: list[str | None] = ["" for _ in cells]
        active = [(i, text.strip(), token) for i, (text, token) in enumerate(cells) if text.strip()]
        if not active:
            return values
        increment_model_ref(model_size)
        try:
            model, tokenizer = get_model_and_tokenizer(model_size)
            entry = get_translation_model(model_size)
            target_tags = entry is not None and entry.language_tagging is LanguageTagging.TARGET_TAG
            sources = []
            indices = []
            prefixes = []
            for index, text, token in active:
                encoded = tokenizer.convert_ids_to_tokens(tokenizer.encode(f"{token} {text}" if target_tags else text))
                if not encoded:
                    continue
                if not target_tags:
                    encoded[0] = source_token
                    prefixes.append([token])
                sources.append(encoded)
                indices.append((index, token))
            if not sources:
                return values
            options = {} if target_tags else {"target_prefix": prefixes}
            results = _translate_ct2(
                model_size, model, sources, beam_size=1, max_decoding_length=256, **options
            )
            for (index, token), result in zip(indices, results, strict=True):
                if not result.hypotheses:
                    continue
                tokens = result.hypotheses[0]
                if not target_tags and tokens and tokens[0] == token:
                    tokens = tokens[1:]
                ids = tokenizer.convert_tokens_to_ids(tokens)
                # Match each model's existing single-target decoder (MADLAD strips
                # special tokens; NLLB retains them after removing its language prefix).
                values[index] = tokenizer.decode(ids, skip_special_tokens=target_tags).strip()
            return values
        except LocalEntryNotFoundError:
            logger.error(
                "[CT2] Model %r is not downloaded. An Admin must download it on the Translation models page.",
                model_size,
            )
            for index, _, _ in active:
                values[index] = None
            return values
        except ModelMemoryBudgetError as exc:
            log_refused_load(model_size, exc)
            for index, _, _ in active:
                values[index] = None
            return values
        except (RuntimeError, ValueError, OSError) as exc:
            # Model/native failures fail the call without disclosing transcript or glossary text.
            logger.warning("[CT2] Batch inference failed for model %s (%s)", model_size, type(exc).__name__)
            for index, _, _ in active:
                values[index] = None
            return values
        finally:
            decrement_model_ref(model_size)

    def _warn_prompt_settings(self, persona: str | None, style: str | None) -> None:
        ignored = [name for name, value in (("persona", persona), ("style", style)) if value]
        if ignored and not LocalProvider._warned_unsupported_settings:
            LocalProvider._warned_unsupported_settings = True
            logger.warning(
                "[NLLB] The local provider ignores %s: NLLB takes no system prompt. "
                "Select a cloud translation provider for these settings to take effect.",
                ", ".join(ignored),
            )

    async def translate(
        self,
        provider_name: str,
        text: str,
        target_lang_name: str,
        target_lang_code: str,
        source_lang_name: str,
        model: str,
        api_key: str | None,
        persona: str | None = None,
        style: str | None = None,
        vocabulary_entries: Sequence[Any] = (),
        source_lang_code: str = "",
    ) -> str | None:
        """Translate a single text using a local sequence-to-sequence model."""
        logger.debug(
            f"[NLLB] translate called: source='{source_lang_name}' -> target='{target_lang_name}' "
            f"model='{model}' text_len={len(text)}"
        )
        # A room left on a model the operator no longer offers stops here. The live demo's model
        # is the operator's own setting, so it works even when rooms are not offered it.
        if not settings.local_translation_allows(model) and model != settings.live_demo_translation_model:
            logger.error("[NLLB] Model %r is not offered on this server (LOCAL_TRANSLATION_MODELS)", model)
            return None
        # NLLB is sequence-to-sequence and has no system-prompt channel, so persona and style
        # cannot be applied here (glossary terms are, through placeholders). Say so once per
        # process rather than letting configured settings look active.
        self._warn_prompt_settings(persona, style)

        target_lang_token = _engine_code(model, target_lang_code, target_lang_name)
        source_lang_token = _engine_code(model, source_lang_code, source_lang_name)
        entry = get_translation_model(model)
        # A target-tag model (MADLAD-400) detects the spoken language itself and is told only the
        # target, so a source language it has no tag for, or none at all, does not stop it.
        needs_source = entry is None or entry.language_tagging is not LanguageTagging.TARGET_TAG
        if not target_lang_token:
            logger.error("[NLLB] Model %r does not translate into %r (%s)", model, target_lang_code, target_lang_name)
            return None
        if not source_lang_token and needs_source:
            logger.error("[NLLB] Model %r does not translate from %r (%s)", model, source_lang_code, source_lang_name)
            return None
        source_lang_token = source_lang_token or ""

        logger.debug(
            f"[NLLB] Language tokens resolved: source_token='{source_lang_token}' target_token='{target_lang_token}'"
        )
        segment = protect_terms(text, vocabulary_entries)
        if segment.target_terms:
            translated = await _in_thread(
                self._run_inference, segment.text, source_lang_token, target_lang_token, model
            )
            if translated is None:
                return None
            restored = restore_terms(translated, segment)
            if restored is not None:
                return restored
            # Never show a placeholder to listeners: translate the original segment instead.
            logger.debug("[NLLB] Glossary placeholders did not survive translation; using the plain translation")
        return await _in_thread(self._run_inference, text, source_lang_token, target_lang_token, model)

    def _run_inference(self, text: str, source_lang_token: str, target_lang_token: str, model_size: str) -> str | None:
        if not text or not text.strip():
            return ""
        increment_model_ref(model_size)
        try:
            model, tokenizer = get_model_and_tokenizer(model_size)
            entry = get_translation_model(model_size)
            if entry is not None and entry.language_tagging is LanguageTagging.TARGET_TAG:
                return _translate_with_target_tag(model, tokenizer, text.strip(), target_lang_token, model_size)

            source = tokenizer.convert_ids_to_tokens(tokenizer.encode(text.strip()))
            if not source:
                return ""

            # The tokenizer puts English (eng_Latn for NLLB, __en__ for M2M100) as the first token.
            # We must replace it with the actual source language token for the model to translate correctly.
            source[0] = source_lang_token
            # beam_size=1 provides 3x-4x speedup with high accuracy for real-time text
            results = _translate_ct2(
                model_size,
                model,
                [source],
                target_prefix=[[target_lang_token]],
                beam_size=1,
                max_decoding_length=256,
            )
            if not results or not results[0].hypotheses:
                return ""
            target = results[0].hypotheses[0]
            # Strip target language prefix token if present
            if target and target[0] == target_lang_token:
                target = target[1:]
            translated_text = tokenizer.decode(tokenizer.convert_tokens_to_ids(target))
            return translated_text.strip()

        except LocalEntryNotFoundError:
            logger.error(
                "[NLLB] Model %r is not downloaded. An Admin must download it on the Translation models page.",
                model_size,
            )
            return None
        except ModelMemoryBudgetError as exc:
            log_refused_load(model_size, exc)
            return None
        except Exception as e:
            import traceback

            logger.error(
                f"[NLLB] _run_inference failed: {e}\n"
                f"source_token={source_lang_token}, target_token={target_lang_token}, model={model_size}\n"
                f"{traceback.format_exc()}"
            )
            return None
        finally:
            decrement_model_ref(model_size)
