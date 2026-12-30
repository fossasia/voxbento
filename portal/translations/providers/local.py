from __future__ import annotations

import asyncio
import gc
import hashlib
import logging
import os
import re
import threading
import time
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import ctranslate2
    from transformers import PreTrainedTokenizer, PreTrainedTokenizerFast

import huggingface_hub
import pycountry
from huggingface_hub import constants as hub_constants
from huggingface_hub.file_download import repo_folder_name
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
        model_size = getattr(self, "_custom_model_id", "nllb-200-distilled-600M")
        if getattr(self, "unit", "it") != "B" and self.total:
            with _progress_lock:
                progress = _download_progress.setdefault(
                    model_size, {"n": 0, "total": 0, "rate": 0, "status": "downloading"}
                )
                progress["files_done"] = self.n
                progress["files_total"] = self.total
            return
        if hasattr(self, "total") and self.total is not None and self.total > 10 * 1024 * 1024:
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


_SHA256_NAME = re.compile(r"[0-9a-f]{64}")


class ChecksumMismatchError(Exception):
    pass


class IncompleteSnapshotError(Exception):
    pass


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _expected_lfs_digests(repo: str, revision: str, paths: list[str]) -> dict[str, str]:
    infos = huggingface_hub.HfApi().get_paths_info(repo, paths, revision=revision)
    return {info.path: info.lfs.sha256 for info in infos if getattr(info, "lfs", None)}


VERIFIED_MARKER = ".voxbento-verified"
UNVERIFIED_MARKER = ".voxbento-unverified"


def _mark(snapshot: str, *, verified: bool) -> None:
    folder = Path(snapshot)
    (folder / (UNVERIFIED_MARKER if verified else VERIFIED_MARKER)).unlink(missing_ok=True)
    (folder / (VERIFIED_MARKER if verified else UNVERIFIED_MARKER)).touch()


def _unverified(snapshot: str) -> bool:
    return (Path(snapshot) / UNVERIFIED_MARKER).exists()


def _verify_checksums(snapshot: str, repo: str, revision: str) -> None:
    copies = []
    for path in sorted(Path(snapshot).rglob("*")):
        if not path.is_file() or path.name in (VERIFIED_MARKER, UNVERIFIED_MARKER):
            continue
        if not path.is_symlink():
            copies.append(path)
            continue
        blob = path.parent / os.readlink(path)
        if not _SHA256_NAME.fullmatch(blob.name):
            continue
        content = path.resolve()
        if _sha256(content) != blob.name:
            content.unlink(missing_ok=True)
            blob.unlink(missing_ok=True)
            raise ChecksumMismatchError(str(path.relative_to(snapshot)))
    if not copies:
        return
    expected = _expected_lfs_digests(repo, revision, [str(path.relative_to(snapshot)) for path in copies])
    for path in copies:
        name = str(path.relative_to(snapshot))
        if name in expected and _sha256(path) != expected[name]:
            path.unlink(missing_ok=True)
            raise ChecksumMismatchError(name)


_REQUIRED_FILES = ("config.json", "model.bin")
_TOKENIZER_FILES = ("tokenizer.json", "tokenizer_config.json", "sentencepiece.bpe.model", "spiece.model", "vocab.json")
_TOKENIZER_FILES_BY_TYPE = {"m2m_100": ("vocab.json", "sentencepiece.bpe.model")}


def _has_vocabulary(snapshot: Path) -> bool:
    def present(stem: str) -> bool:
        return any((snapshot / f"{stem}{suffix}").is_file() for suffix in (".json", ".txt"))

    return present("shared_vocabulary") or (present("source_vocabulary") and present("target_vocabulary"))


def _complete(snapshot: Path, model_size: str) -> bool:
    if not all((snapshot / name).is_file() for name in _REQUIRED_FILES) or not _has_vocabulary(snapshot):
        return False
    entry = get_translation_model(model_size)
    needed = _TOKENIZER_FILES_BY_TYPE.get(entry.tokenizer_type) if entry and entry.tokenizer_type else None
    if needed:
        return all((snapshot / name).is_file() for name in needed)
    return any((snapshot / name).is_file() for name in _TOKENIZER_FILES)


def _earlier_snapshot(model_size: str) -> str | None:
    entry = get_translation_model(model_size)
    if entry is None:
        return None
    snapshots = Path(
        hub_constants.HF_HUB_CACHE, repo_folder_name(repo_id=entry.hf_repo, repo_type="model"), "snapshots"
    )
    try:
        candidates = sorted(
            (p for p in snapshots.iterdir() if p.is_dir() and p.name != entry.hf_revision),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None
    for candidate in candidates:
        try:
            found = huggingface_hub.snapshot_download(
                repo_id=entry.hf_repo, revision=candidate.name, local_files_only=True
            )
        except LocalEntryNotFoundError:
            continue
        if _complete(Path(found), model_size) and not _unverified(found):
            return found
    return None


def _failed(model_size: str, message: str, *, rejected: bool = False) -> None:
    with _progress_lock:
        _download_progress[model_size].update(status="error", error=message, rejected=rejected)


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

        snapshot = snapshot_download(repo_id=hf_repo_id, revision=rev, tqdm_class=ScopedTqdm)
        if not (Path(snapshot) / VERIFIED_MARKER).exists():
            _mark(snapshot, verified=False)
        try:
            _verify_checksums(snapshot, hf_repo_id, rev)
            if not _complete(Path(snapshot), model_size):
                raise IncompleteSnapshotError(snapshot)
        except (ChecksumMismatchError, IncompleteSnapshotError):
            _mark(snapshot, verified=False)
            raise
        except Exception:
            if not (Path(snapshot) / VERIFIED_MARKER).exists():
                _mark(snapshot, verified=False)
            raise
        _mark(snapshot, verified=True)
        with _load_lock:
            with _model_lock:
                loaded = _loaded_models.get(model_size)
                if loaded is not None and loaded.path != snapshot:
                    del _loaded_models[model_size]
            with _progress_lock:
                _download_progress[model_size]["status"] = "completed"
    except ChecksumMismatchError as e:
        logger.error("Model %s: %s did not match its checksum and was removed", model_size, e)
        _failed(model_size, "A downloaded file did not match its checksum.", rejected=True)
    except IncompleteSnapshotError:
        logger.error("Model %s: the downloaded snapshot is missing model or tokenizer files", model_size)
        _failed(model_size, "The download did not finish.", rejected=True)
    except Exception as e:
        logger.error(f"Failed manual download: {e}")
        _failed(model_size, "The download did not finish.")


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

        found = snapshot_download(repo_id=hf_repo_id, revision=rev, local_files_only=True)
        if _unverified(found):
            return {"status": "error", "error": "The download did not pass its checks.", "rejected": True}
        if not _complete(Path(found), model_size):
            return {"status": "outdated"} if _earlier_snapshot(model_size) else {}
        return {"status": "completed", "n": 1, "total": 1, "rate": 0}
    except LocalEntryNotFoundError:
        return {"status": "outdated"} if _earlier_snapshot(model_size) else {}
    except Exception as exc:
        logger.warning("Local model cache lookup failed (%s); download status unavailable", type(exc).__name__)
        return {}


@dataclass
class ModelEntry:
    model: ctranslate2.Translator
    tokenizer: PreTrainedTokenizer | PreTrainedTokenizerFast
    last_used: float
    path: str | None = None


#: Translations one loaded model runs at once. Each model's scheduler sends no more than this (#1188).
CT2_INTER_THREADS = 1

_loaded_models = {}
_active_translations_per_model = {}
_model_lock = threading.Lock()
_load_lock = threading.Lock()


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

        logger.info(f"Loading NLLB model: {model_size}")
        import ctranslate2
        import transformers
        from huggingface_hub import snapshot_download

        if os.path.exists(model_size):
            local_model_path = model_size
        else:
            # Only an Admin downloads a model (#1191), so a room translating never fetches one.
            hf_repo_id, rev = _hf_source(model_size)
            with _progress_lock:
                progress = _download_progress.get(model_size, {})
                unusable = progress.get("status") == "downloading" or progress.get("rejected", False)
            try:
                if unusable:
                    raise LocalEntryNotFoundError(f"{model_size} is downloading or failed verification")
                local_model_path = snapshot_download(repo_id=hf_repo_id, revision=rev, local_files_only=True)
                if _unverified(local_model_path):
                    raise LocalEntryNotFoundError(f"{model_size} revision {rev[:12]} did not pass its checks")
                if not _complete(Path(local_model_path), model_size):
                    raise LocalEntryNotFoundError(f"{model_size} revision {rev[:12]} is incomplete on disk")
            except LocalEntryNotFoundError:
                local_model_path = _earlier_snapshot(model_size)
                if local_model_path is None:
                    raise
                logger.warning(
                    "Model %s: revision %s is not downloaded yet, so the earlier download is used until an Admin "
                    "updates it on the Translation models page.",
                    model_size,
                    rev[:12],
                )

        entry = get_translation_model(model_size)
        if entry and entry.tokenizer_type:
            tokenizer_options = {"tokenizer_type": entry.tokenizer_type}
        else:
            tokenizer_options = {"src_lang": "eng_Latn"}
        tokenizer = transformers.AutoTokenizer.from_pretrained(local_model_path, revision="main", **tokenizer_options)  # nosec
        cpu_count = os.cpu_count() or 4
        intra_threads = min(cpu_count, 2)
        model = ctranslate2.Translator(
            local_model_path,
            device="cpu",
            compute_type="int8",
            inter_threads=CT2_INTER_THREADS,
            intra_threads=intra_threads,
        )

        with _model_lock:
            _loaded_models[model_size] = ModelEntry(
                model=model, tokenizer=tokenizer, last_used=time.time(), path=local_model_path
            )
            return _loaded_models[model_size].model, _loaded_models[model_size].tokenizer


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


def _translate_with_target_tag(model, tokenizer, text: str, target_tag: str) -> str:
    """Translate with a model that reads a ``<2xx>`` target tag in front of the text (MADLAD-400).

    The model detects the source language itself, so only the target is named.
    """
    source = tokenizer.convert_ids_to_tokens(tokenizer.encode(f"{target_tag} {text}"))
    results = model.translate_batch([source], beam_size=1, max_decoding_length=256)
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
            results = model.translate_batch(sources, beam_size=1, max_decoding_length=256, **options)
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
                return _translate_with_target_tag(model, tokenizer, text.strip(), target_lang_token)

            source = tokenizer.convert_ids_to_tokens(tokenizer.encode(text.strip()))
            if not source:
                return ""

            # The tokenizer puts English (eng_Latn for NLLB, __en__ for M2M100) as the first token.
            # We must replace it with the actual source language token for the model to translate correctly.
            source[0] = source_lang_token
            # beam_size=1 provides 3x-4x speedup with high accuracy for real-time text
            results = model.translate_batch(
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
