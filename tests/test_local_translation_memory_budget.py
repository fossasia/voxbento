"""Memory budget, LRU eviction, and CUDA/CPU fallback for built-in translation models (#1193)."""

from __future__ import annotations

import concurrent.futures
import logging
import sys
import threading
import time
import weakref
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from huggingface_hub.utils import LocalEntryNotFoundError
from pydantic import ValidationError

from portal import live_demo
from portal.config import Settings
from portal.translations.engine import EngineKind, Language, TranslationContext
from portal.translations.providers import local
from portal.translations.providers.local import (
    LocalProvider,
    ModelEntry,
    ModelMemoryBudgetError,
    get_model_and_tokenizer,
    make_room_for,
)
from portal.translations.registry import LanguageTagging, TranslationModel

NLLB = "nllb-200-distilled-600M"
MADLAD = "madlad400-3b-mt"
M2M_SMALL = "m2m100_418M"
M2M_LARGE = "m2m100_1.2B"

#: Registry sizes for synthetic models in focused unit tests, in MB.
SIZES: dict[str, int] = {
    "model-a": 600,
    "model-b": 600,
    "model-c": 600,
    "model-d": 1000,
    "huge": 5000,
}


class FakeTokenizer:
    def encode(self, text: str) -> list[str]:
        return ["eng_Latn", *text.split()]

    def convert_ids_to_tokens(self, ids: list[str]) -> list[str]:
        return list(ids)

    def convert_tokens_to_ids(self, tokens: list[str]) -> list[str]:
        return list(tokens)

    def decode(self, ids: list[str], **kwargs) -> str:
        return " ".join(ids)


@pytest.fixture(autouse=True)
def isolated_model_cache(monkeypatch):
    """Isolate all module-level model, reference, refusal, and fallback caches per test."""
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 1300)
    real_lookup = local.get_translation_model

    def lookup(model_id: str):
        if model_id in SIZES:
            return TranslationModel(
                id=model_id,
                engine_kind=EngineKind.CT2_SEQ2SEQ,
                hf_repo=f"test/{model_id}",
                hf_revision="0" * 40,
                languages={"en": "eng_Latn", "fr": "fra_Latn", "de": "deu_Latn"},
                approx_ram_mb=SIZES[model_id],
                supports_prompt=False,
                supports_multi_target_batch=True,
                licence="MIT",
                language_tagging=LanguageTagging.LANGUAGE_TOKENS,
            )
        return real_lookup(model_id)

    monkeypatch.setattr(local, "get_translation_model", lookup)
    with (
        patch.dict(local._loaded_models, {}, clear=True),
        patch.dict(local._active_translations_per_model, {}, clear=True),
        patch.dict(local._in_flight_translators, {}, clear=True),
        patch.dict(local._retiring_memory_mb, {}, clear=True),
        patch.dict(local._refusal_logged, {}, clear=True),
    ):
        saved_fallbacks = set(local._cpu_fallback_models)
        saved_cuda_unavailable = local._cuda_unavailable
        local._cpu_fallback_models.clear()
        local._cuda_unavailable = False
        try:
            yield
        finally:
            local._cpu_fallback_models.clear()
            local._cpu_fallback_models.update(saved_fallbacks)
            local._cuda_unavailable = saved_cuda_unavailable


def _seed(name: str, last_used: float, *, device: str = "cpu", model=None, model_path: str = "/cache/model") -> None:
    local._loaded_models[name] = ModelEntry(
        model=object() if model is None else model,
        tokenizer=FakeTokenizer(),
        last_used=last_used,
        device=device,
        model_path=model_path,
    )


# ── Settings ───────────────────────────────────────────────────────────────


def test_memory_budget_setting_defaults_to_unlimited_and_rejects_negatives(monkeypatch):
    monkeypatch.delenv("LOCAL_TRANSLATION_MEMORY_MB", raising=False)
    assert Settings(_env_file=None).local_translation_memory_mb == 0
    monkeypatch.setenv("LOCAL_TRANSLATION_MEMORY_MB", "2048")
    assert Settings(_env_file=None).local_translation_memory_mb == 2048
    with pytest.raises(ValidationError):
        Settings(_env_file=None, local_translation_memory_mb=-1)


# ── Memory budget & LRU eviction ───────────────────────────────────────────


def test_zero_budget_means_no_limit(monkeypatch):
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 0)
    _seed("model-a", 1.0)
    _seed("model-b", 2.0)

    make_room_for("huge")

    assert set(local._loaded_models) == {"model-a", "model-b"}


def test_fits_within_remaining_budget_without_evicting():
    _seed("model-a", 1.0)

    make_room_for("model-b")

    assert set(local._loaded_models) == {"model-a"}


def test_evicts_least_recently_used_idle_model_and_touching_updates_recency():
    _seed("model-a", 10.0)
    _seed("model-b", 20.0)

    # Touch model-a through get_model_and_tokenizer so it becomes the most recently used model.
    get_model_and_tokenizer("model-a")
    make_room_for("model-c")

    assert set(local._loaded_models) == {"model-a"}


def test_evicts_multiple_idle_models_in_lru_order_until_budget_fits(monkeypatch):
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 1600)
    _seed("model-a", 1.0)
    _seed("model-b", 2.0)
    _seed("model-c", 3.0)

    # 1800 MB loaded; model-d needs 1000 MB in a 1600 MB budget -> evicts model-a and model-b, keeps model-c.
    make_room_for("model-d")

    assert set(local._loaded_models) == {"model-c"}


def test_never_evicts_a_model_with_active_references():
    _seed("model-a", 1.0)
    local.increment_model_ref("model-a")
    _seed("model-b", 50.0)

    # model-a is older, but in use; model-b is idle and evicted instead.
    make_room_for("model-c")

    assert set(local._loaded_models) == {"model-a"}


def test_refuses_when_active_models_leave_insufficient_room_without_evicting_idle_models():
    _seed("model-a", 1.0)
    local.increment_model_ref("model-a")
    _seed("model-b", 2.0)

    # Budget is 1300 MB; active model-a takes 600 MB, so model-d (1000 MB) cannot fit even if model-b is freed.
    with pytest.raises(ModelMemoryBudgetError, match=r"model-d.*1000 MB.*600 MB.*1300 MB"):
        make_room_for("model-d")

    assert set(local._loaded_models) == {"model-a", "model-b"}


def test_refuses_model_exceeding_entire_budget_before_touching_disk():
    _seed("model-a", 1.0)

    with (
        patch("huggingface_hub.snapshot_download") as hub,
        patch("transformers.AutoTokenizer.from_pretrained") as tok,
        pytest.raises(ModelMemoryBudgetError, match=r"huge needs about 5000 MB, more than the 1300 MB"),
    ):
        get_model_and_tokenizer("huge")

    hub.assert_not_called()
    tok.assert_not_called()
    assert set(local._loaded_models) == {"model-a"}


def test_check_only_mode_and_failed_loads_preserve_or_restore_idle_models(tmp_path):
    class WeakableTranslator:
        pass

    evictable = WeakableTranslator()
    evictable_ref = weakref.ref(evictable)
    _seed("model-a", 1.0, model=evictable, model_path="/cache/model-a")
    del evictable
    _seed("model-b", 2.0, model_path="/cache/model-b")

    make_room_for("model-c", evict=False)
    assert set(local._loaded_models) == {"model-a", "model-b"}

    with (
        patch("huggingface_hub.snapshot_download", side_effect=LocalEntryNotFoundError("missing")),
        pytest.raises(LocalEntryNotFoundError),
    ):
        get_model_and_tokenizer("model-c")
    assert set(local._loaded_models) == {"model-a", "model-b"}

    folder = str(tmp_path)
    with (
        patch.dict(SIZES, {folder: 600}),
        patch("transformers.AutoTokenizer.from_pretrained", side_effect=OSError("bad tokenizer")),
        pytest.raises(OSError, match="bad tokenizer"),
    ):
        get_model_and_tokenizer(folder)
    assert set(local._loaded_models) == {"model-a", "model-b"}

    # Even if CTranslate2 itself fails after eviction, the old translator was freed before allocation
    # (staying within budget) AND the evicted model is restored afterwards so it stays ready in cache.
    freed_before_alloc: list[bool] = []

    def fail_only_new_model(path, **kwargs):
        if path == "/cache/model-c":
            freed_before_alloc.append(evictable_ref() is None)
            raise RuntimeError("corrupt model.bin")
        return WeakableTranslator()

    with (
        patch("huggingface_hub.snapshot_download", return_value="/cache/model-c"),
        patch("transformers.AutoTokenizer.from_pretrained", return_value=FakeTokenizer()),
        patch("ctranslate2.get_cuda_device_count", return_value=0),
        patch("ctranslate2.Translator", side_effect=fail_only_new_model),
        pytest.raises(RuntimeError, match="corrupt model.bin"),
    ):
        get_model_and_tokenizer("model-c")

    assert freed_before_alloc == [True]
    assert set(local._loaded_models) == {"model-a", "model-b"}
    assert local._loaded_models["model-a"].last_used == 1.0


def test_unregistered_custom_model_is_not_counted_or_evicted_by_budget():
    _seed("custom/operator-build", 0.5)
    _seed("model-a", 1.0)
    _seed("model-b", 2.0)

    # Evicting custom/operator-build (0 MB) would free no counted budget; model-a (600 MB) is evicted instead.
    make_room_for("model-c")

    assert set(local._loaded_models) == {"custom/operator-build", "model-b"}


def test_real_registry_entries_enforce_budget_and_lru_eviction(monkeypatch):
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 1500)

    with (
        patch("huggingface_hub.snapshot_download", return_value="/cache/model"),
        patch("transformers.AutoTokenizer.from_pretrained", return_value=FakeTokenizer()),
        patch("ctranslate2.get_cuda_device_count", return_value=0),
        patch("ctranslate2.Translator", side_effect=lambda *args, **kwargs: MagicMock()),
    ):
        # NLLB (600 MB) + M2M100 418M (500 MB) = 1100 MB <= 1500 MB
        get_model_and_tokenizer(NLLB)
        local._loaded_models[NLLB].last_used = 10.0
        get_model_and_tokenizer(M2M_SMALL)
        local._loaded_models[M2M_SMALL].last_used = 20.0
        assert set(local._loaded_models) == {NLLB, M2M_SMALL}

        # M2M100 1.2B (1250 MB) needs both NLLB and M2M_SMALL evicted to get 1250 <= 1500 MB
        get_model_and_tokenizer(M2M_LARGE)
        assert set(local._loaded_models) == {M2M_LARGE}

        # MADLAD-400 3B (3200 MB) > 1500 MB budget -> refused cleanly, M2M100 1.2B stays loaded
        with pytest.raises(ModelMemoryBudgetError, match=r"madlad400-3b-mt.*3200 MB.*1500 MB"):
            get_model_and_tokenizer(MADLAD)
        assert set(local._loaded_models) == {M2M_LARGE}


# ── Single & Batch Inference Refusal + Throttled Logging ───────────────────


def test_single_inference_logs_refusal_throttles_repeats_and_resets_after_load(monkeypatch, caplog):
    provider = LocalProvider()
    _seed("model-a", 1.0)
    local.increment_model_ref("model-a")
    _seed("model-b", 2.0)
    local.increment_model_ref("model-b")

    refs_during_refusal: list[int] = []
    real_log_refused = local.log_refused_load

    def spy_log_refused(model_size: str, error: ModelMemoryBudgetError) -> None:
        refs_during_refusal.append(local._active_translations_per_model.get(model_size, 0))
        real_log_refused(model_size, error)

    monkeypatch.setattr(local, "log_refused_load", spy_log_refused)

    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            assert provider._run_inference("Hello", "eng_Latn", "fra_Latn", "model-c") is None

    assert refs_during_refusal == [1, 1, 1]
    assert caplog.text.count("Cannot load model model-c") == 1
    assert "Not enough memory to load model-c" in caplog.text
    assert local._active_translations_per_model.get("model-c", 0) == 0

    # Release references so model-c can load, which resets refusal throttling for model-c.
    local.decrement_model_ref("model-a")
    local.decrement_model_ref("model-b")
    with (
        patch("huggingface_hub.snapshot_download", return_value="/cache/model"),
        patch("transformers.AutoTokenizer.from_pretrained", return_value=FakeTokenizer()),
        patch("ctranslate2.get_cuda_device_count", return_value=0),
        patch("ctranslate2.Translator", return_value=MagicMock()),
    ):
        get_model_and_tokenizer("model-c")
    assert "model-c" not in local._refusal_logged


@pytest.mark.anyio
async def test_multi_target_batch_inference_logs_refusal_and_releases_reference(monkeypatch, caplog):
    monkeypatch.setattr(local.settings, "local_translation_models", f"{NLLB},{M2M_LARGE}")
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 1500)
    _seed(NLLB, 1.0)
    local.increment_model_ref(NLLB)

    refs_during_refusal: list[int] = []
    real_log_refused = local.log_refused_load

    def spy_log_refused(model_size: str, error: ModelMemoryBudgetError) -> None:
        refs_during_refusal.append(local._active_translations_per_model.get(model_size, 0))
        real_log_refused(model_size, error)

    monkeypatch.setattr(local, "log_refused_load", spy_log_refused)

    with caplog.at_level(logging.ERROR):
        rows = await LocalProvider().translate_batch(
            Language("en", "English"),
            [Language("fr", "French"), Language("de", "German")],
            ["Hello", " "],
            TranslationContext(),
            model=M2M_LARGE,
        )

    assert refs_during_refusal == [1]
    assert rows == [[None, None], ["", ""]]
    assert f"Cannot load model {M2M_LARGE}" in caplog.text
    assert local._active_translations_per_model.get(M2M_LARGE, 0) == 0


# ── GPU (CUDA) Detection & CPU Fallback ────────────────────────────────────


@pytest.mark.parametrize(
    ("cuda_count", "expected_device", "expected_compute_type"),
    [
        (1, "cuda", "auto"),
        (0, "cpu", "int8"),
    ],
)
def test_uses_gpu_when_present_and_cpu_otherwise(
    monkeypatch, tmp_path, cuda_count, expected_device, expected_compute_type
):
    calls: list[tuple[str, str]] = []

    def fake_translator(path, *, device, compute_type, **kwargs):
        calls.append((device, compute_type))
        return SimpleNamespace(device=device)

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: cuda_count, Translator=fake_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    folder = str(tmp_path)
    model, _ = get_model_and_tokenizer(folder)

    assert calls == [(expected_device, expected_compute_type)]
    assert model.device == expected_device
    assert local._loaded_models[folder].device == expected_device


def test_falls_back_to_cpu_when_cuda_probe_or_load_fails_and_remembers_fallback(monkeypatch, tmp_path, caplog):
    calls: list[tuple[str, str]] = []

    def failing_gpu_translator(path, *, device, compute_type, **kwargs):
        calls.append((device, compute_type))
        if device == "cuda":
            raise RuntimeError("CUDA out of memory")
        return SimpleNamespace(device=device)

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=failing_gpu_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    folder = str(tmp_path)
    with caplog.at_level(logging.WARNING):
        model, _ = get_model_and_tokenizer(folder)
        assert calls == [("cuda", "auto"), ("cpu", "int8")]
        assert model.device == "cpu"
        assert local._loaded_models[folder].device == "cpu"
        assert "falling back to CPU: CUDA out of memory" in caplog.text

        # If evicted later and loaded again, it goes straight to CPU without retrying broken CUDA.
        del local._loaded_models[folder]
        calls.clear()
        get_model_and_tokenizer(folder)
        assert calls == [("cpu", "int8")]


def test_falls_back_to_cpu_when_cuda_device_count_probe_raises(monkeypatch, tmp_path, caplog):
    calls: list[tuple[str, str]] = []

    def broken_probe():
        raise RuntimeError("CUDA driver version is insufficient")

    def fake_translator(path, *, device, compute_type, **kwargs):
        calls.append((device, compute_type))
        return SimpleNamespace(device=device)

    fake_ct2 = SimpleNamespace(get_cuda_device_count=broken_probe, Translator=fake_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    with caplog.at_level(logging.WARNING):
        get_model_and_tokenizer(str(tmp_path))

    assert calls == [("cpu", "int8")]
    assert "CUDA device check failed" in caplog.text


def test_runtime_cuda_failure_releases_cuda_model_before_cpu_allocation_and_keeps_active_models(monkeypatch, caplog):
    """Failed CUDA translator must be freed before allocating its CPU replacement so budget is never exceeded."""
    _seed("model-a", 1.0)
    local.increment_model_ref("model-a")

    created_devices: list[tuple[str, str]] = []
    cuda_refs: list[weakref.ReferenceType] = []
    cuda_freed_before_cpu_alloc: list[bool] = []

    class BrokenCudaTranslator:
        def translate_batch(self, sources, **options):
            raise RuntimeError("Library libcublas.so.12 is not found or cannot be loaded")

    class WorkingCpuTranslator:
        def __init__(self):
            self.calls = 0

        def translate_batch(self, sources, **options):
            self.calls += 1
            prefixes = options.get("target_prefix", [["<2fr>"]] * len(sources))
            return [SimpleNamespace(hypotheses=[[*prefix, "Bonjour"]]) for prefix in prefixes]

    cpu_translator = WorkingCpuTranslator()

    def make_translator(path, *, device, compute_type, **kwargs):
        created_devices.append((device, compute_type))
        if device == "cuda":
            inst = BrokenCudaTranslator()
            cuda_refs.append(weakref.ref(inst))
            return inst
        cuda_freed_before_cpu_alloc.append(all(ref() is None for ref in cuda_refs))
        return cpu_translator

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    provider = LocalProvider()
    with (
        patch("huggingface_hub.snapshot_download", return_value="/cache/nllb"),
        caplog.at_level(logging.WARNING),
    ):
        first = provider._run_inference("Hello", "eng_Latn", "fra_Latn", NLLB)
        second = provider._run_inference("Hello again", "eng_Latn", "fra_Latn", NLLB)

        assert first == "Bonjour"
        assert second == "Bonjour"
        assert created_devices == [("cuda", "auto"), ("cpu", "int8")]
        assert cuda_freed_before_cpu_alloc == [True]
        assert cpu_translator.calls == 2
        assert local._loaded_models[NLLB].device == "cpu"
        assert "model-a" in local._loaded_models
        assert "CUDA inference failed for translation model nllb-200-distilled-600M, reloading on CPU" in caplog.text
        # A missing CUDA runtime library disables CUDA process-wide so other models go straight to CPU.
        assert local._cuda_unavailable is True
        created_devices.clear()
        get_model_and_tokenizer(M2M_SMALL)
        assert created_devices == [("cpu", "int8")]


def test_concurrent_runtime_cuda_failures_both_recover_on_shared_cpu_fallback(monkeypatch):
    """When thread 2 fails after thread 1 already swapped to CPU, thread 2 still recovers via the cached CPU model."""
    call_lock = threading.Lock()
    entered = 0
    second_entered = threading.Event()
    cpu_ran = threading.Event()
    cpu_creations = 0

    class BrokenCudaTranslator:
        def translate_batch(self, sources, **options):
            nonlocal entered
            with call_lock:
                entered += 1
                idx = entered
            if idx == 1:
                assert second_entered.wait(timeout=5.0)
            else:
                second_entered.set()
                assert cpu_ran.wait(timeout=5.0)
            raise RuntimeError("CUDA out of memory")

    class WorkingCpuTranslator:
        def translate_batch(self, sources, **options):
            cpu_ran.set()
            prefixes = options.get("target_prefix", [["fra_Latn"]] * len(sources))
            return [SimpleNamespace(hypotheses=[[*prefix, "Bonjour"]]) for prefix in prefixes]

    def make_translator(path, *, device, compute_type, **kwargs):
        nonlocal cpu_creations
        if device == "cuda":
            return BrokenCudaTranslator()
        cpu_creations += 1
        return WorkingCpuTranslator()

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    provider = LocalProvider()
    with patch("huggingface_hub.snapshot_download", return_value="/cache/nllb"):
        # Pre-load the CUDA translator so both threads share the exact same CUDA instance.
        get_model_and_tokenizer(NLLB)
        assert local._loaded_models[NLLB].device == "cuda"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(provider._run_inference, "Hello", "eng_Latn", "fra_Latn", NLLB),
                pool.submit(provider._run_inference, "World", "eng_Latn", "fra_Latn", NLLB),
            ]
            results = [f.result(timeout=5.0) for f in futures]

    assert results == ["Bonjour", "Bonjour"]
    assert cpu_creations == 1
    assert local._loaded_models[NLLB].device == "cpu"


@pytest.mark.anyio
async def test_runtime_cuda_failure_during_multi_target_batch_and_target_tag_reloads_on_cpu(monkeypatch):
    monkeypatch.setattr(local.settings, "local_translation_models", f"{NLLB},{MADLAD}")
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 5000)

    class BrokenCudaTranslator:
        def translate_batch(self, sources, **options):
            raise RuntimeError("CUDA failed with error out of memory")

    class WorkingCpuTranslator:
        def translate_batch(self, sources, **options):
            prefixes = options.get("target_prefix")
            if prefixes:
                return [SimpleNamespace(hypotheses=[[*prefix, "ok"]]) for prefix in prefixes]
            return [SimpleNamespace(hypotheses=[["ok"]]) for _ in sources]

    def make_translator(path, *, device, compute_type, **kwargs):
        return BrokenCudaTranslator() if device == "cuda" else WorkingCpuTranslator()

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    with patch("huggingface_hub.snapshot_download", return_value="/cache/model"):
        provider = LocalProvider()
        rows = await provider.translate_batch(
            Language("en", "English"),
            [Language("fr", "French"), Language("de", "German")],
            ["Hello"],
            TranslationContext(),
            model=NLLB,
        )
        madlad_single = await provider.translate(
            provider_name="local",
            text="Hello",
            target_lang_name="French",
            target_lang_code="fr",
            source_lang_name="English",
            source_lang_code="en",
            model=MADLAD,
            api_key=None,
        )

    assert rows == [["ok", "ok"]]
    assert madlad_single == "ok"
    assert local._loaded_models[NLLB].device == "cpu"
    assert local._loaded_models[MADLAD].device == "cpu"


def test_memory_error_falls_back_to_cpu_and_restores_evicted_idle_models(monkeypatch):
    """MemoryError during CUDA load falls back to CPU; MemoryError on CPU restores evicted models."""
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 1200)
    _seed("model-a", 1.0)
    created: list[tuple[str, str]] = []
    fail_cpu_too = False

    def make_translator(path, *, device, compute_type, **kwargs):
        created.append((device, path))
        if device == "cuda" or fail_cpu_too:
            raise MemoryError("host/device alloc failed")
        return SimpleNamespace(device=device)

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    with patch("huggingface_hub.snapshot_download", side_effect=lambda repo_id, **kw: f"/cache/{repo_id}"):
        model, _ = get_model_and_tokenizer("model-d")
        assert model.device == "cpu"
        assert "model-a" not in local._loaded_models
        assert ("cuda", "/cache/test/model-d") in created

        del local._loaded_models["model-d"]
        fail_cpu_too = True
        _seed("model-a", 1.0, model_path="/cache/test/model-a")
        fail_cpu_too = False
        _seed("model-b", 2.0, model_path="/cache/test/model-b")

        def cpu_oom_for_d(path, *, device, compute_type, **kwargs):
            if "model-d" in path:
                raise MemoryError("cannot allocate model-d")
            return SimpleNamespace(device=device)

        fake_ct2.Translator = cpu_oom_for_d
        with pytest.raises(MemoryError, match="cannot allocate model-d"):
            get_model_and_tokenizer("model-d")

    assert set(local._loaded_models) == {"model-a", "model-b"}


def test_model_specific_cuda_error_keeps_cuda_enabled_for_other_models(monkeypatch):
    """Per-model non-library CUDA errors fall back only for that model without disabling GPU process-wide."""
    created: list[tuple[str, str]] = []

    def make_translator(path, *, device, compute_type, **kwargs):
        created.append((path, device))
        if device == "cuda" and "model-a" in path:
            raise RuntimeError("Unsupported compute type for this model quantization")
        return SimpleNamespace(device=device)

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    with patch("huggingface_hub.snapshot_download", side_effect=lambda repo_id, **kw: f"/cache/{repo_id}"):
        model_a, _ = get_model_and_tokenizer("model-a")
        model_b, _ = get_model_and_tokenizer("model-b")

    assert model_a.device == "cpu"
    assert model_b.device == "cuda"
    assert local._cuda_unavailable is False
    assert "model-a" in local._cpu_fallback_models
    assert "model-b" not in local._cpu_fallback_models


def test_in_flight_retiring_cuda_translator_counts_against_cpu_reload_budget(monkeypatch):
    """A CUDA translator still running in another thread stays in budget until that call exits."""
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 1000)

    in_flight_entered = threading.Event()
    release_in_flight = threading.Event()
    call_lock = threading.Lock()
    entered = 0

    class BrokenCudaTranslator:
        def translate_batch(self, sources, **options):
            nonlocal entered
            with call_lock:
                entered += 1
                idx = entered
            if idx == 1:
                in_flight_entered.set()
                assert release_in_flight.wait(timeout=5.0)
                raise RuntimeError("CUDA out of memory")
            assert in_flight_entered.wait(timeout=5.0)
            raise RuntimeError("CUDA out of memory")

    class WorkingCpuTranslator:
        def translate_batch(self, sources, **options):
            prefixes = options.get("target_prefix", [["fra_Latn"]] * len(sources))
            return [SimpleNamespace(hypotheses=[[*prefix, "Bonjour"]]) for prefix in prefixes]

    def make_translator(path, *, device, compute_type, **kwargs):
        return BrokenCudaTranslator() if device == "cuda" else WorkingCpuTranslator()

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    provider = LocalProvider()
    with patch("huggingface_hub.snapshot_download", return_value="/cache/nllb"):
        get_model_and_tokenizer(NLLB)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(provider._run_inference, "Hello", "eng_Latn", "fra_Latn", NLLB)
            assert in_flight_entered.wait(timeout=5.0)
            # While Thread 1 still holds BrokenCudaTranslator inside translate_batch, NLLB (600 MB) +
            # retiring CUDA (600 MB) = 1200 MB > 1000 MB, so Thread 2 refuses the overlapping CPU alloc.
            f2 = pool.submit(provider._run_inference, "World", "eng_Latn", "fra_Latn", NLLB)
            assert f2.result(timeout=5.0) is None
            release_in_flight.set()
            assert f1.result(timeout=5.0) == "Bonjour"

    assert local._in_flight_translators == {}
    assert local._retiring_memory_mb == {}
    assert NLLB not in local._refusal_logged
    assert local._loaded_models[NLLB].device == "cpu"


def test_evict_idle_models_uses_monotonic_timestamps():
    now = time.monotonic()
    _seed("idle-old", now - 3700)
    _seed("idle-fresh", now - 60)
    _seed("busy-old", now - 3700)
    local.increment_model_ref("busy-old")

    evicted = local.evict_idle_models(now)

    assert evicted == ["idle-old"]
    assert set(local._loaded_models) == {"idle-fresh", "busy-old"}


@pytest.mark.anyio
async def test_live_demo_warm_up_refuses_over_budget_before_downloading(monkeypatch):
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 300)
    monkeypatch.setattr(local.settings, "live_demo_translation_model", NLLB)
    downloads: list[str] = []
    monkeypatch.setattr(live_demo, "get_download_progress", lambda _model: {})
    monkeypatch.setattr(live_demo, "trigger_download", downloads.append)

    demo = SimpleNamespace(ai_source="local", whisper_model=None, voice=False)
    with pytest.raises(ModelMemoryBudgetError, match=r"nllb-200-distilled-600M.*300 MB"):
        await live_demo.warm_up(demo)

    assert downloads == []


@pytest.mark.anyio
async def test_live_demo_warm_up_stages_download_under_active_occupancy_then_refuses_load(monkeypatch):
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 1000)
    monkeypatch.setattr(local.settings, "live_demo_translation_model", NLLB)
    _seed("model-a", 1.0)
    local.increment_model_ref("model-a")
    downloads: list[str] = []

    def fake_progress(_model):
        return {"status": "completed"} if downloads else {}

    monkeypatch.setattr(live_demo, "get_download_progress", fake_progress)
    monkeypatch.setattr(live_demo, "trigger_download", downloads.append)
    monkeypatch.setattr(live_demo, "_warm_error", "")

    demo = SimpleNamespace(ai_source="local", whisper_model=None, voice=False)
    with pytest.raises(ModelMemoryBudgetError, match=r"Not enough memory to load nllb-200-distilled-600M"):
        await live_demo.warm_up(demo)

    assert downloads == [NLLB]
    assert "Not enough memory to load nllb-200-distilled-600M" in live_demo.warm_up_error()
    local.decrement_model_ref("model-a")


def test_borrow_paused_during_tokenization_counts_as_retiring_memory(monkeypatch):
    """A borrower paused in tokenization keeps its CUDA translator claim through CPU reload."""
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 1000)
    tokenizing_started = threading.Event()
    release_tokenizing = threading.Event()

    class PausingTokenizer(FakeTokenizer):
        def encode(self, text: str) -> list[str]:
            if text == "Hello":
                tokenizing_started.set()
                assert release_tokenizing.wait(timeout=5.0)
                return []  # Exercise empty-input exit while still clearing the checkout claim cleanly.
            return super().encode(text)

    class BrokenCudaTranslator:
        def translate_batch(self, sources, **options):
            raise RuntimeError("CUDA out of memory")

    class WorkingCpuTranslator:
        def translate_batch(self, sources, **options):
            return [SimpleNamespace(hypotheses=[["fra_Latn", "Bonjour"]])]

    def make_translator(path, *, device, compute_type, **kwargs):
        return BrokenCudaTranslator() if device == "cuda" else WorkingCpuTranslator()

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: PausingTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    provider = LocalProvider()
    with patch("huggingface_hub.snapshot_download", return_value="/cache/nllb"):
        get_model_and_tokenizer(NLLB)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_tokenizing = pool.submit(provider._run_inference, "Hello", "eng_Latn", "fra_Latn", NLLB)
            assert tokenizing_started.wait(timeout=5.0)
            # While thread A is paused in tokenizer.encode, thread B hits CUDA OOM -> sees A's
            # checkout claim -> 600 MB retiring + 600 MB CPU = 1200 MB > 1000 MB -> refused.
            assert provider._run_inference("World", "eng_Latn", "fra_Latn", NLLB) is None
            release_tokenizing.set()
            assert f_tokenizing.result(timeout=5.0) == ""

    assert local._in_flight_translators == {}
    assert local._retiring_memory_mb == {}


def test_cublas_alloc_failed_stays_per_model_without_disabling_cuda(monkeypatch):
    def make_translator(path, *, device, compute_type, **kwargs):
        if device == "cuda" and "model-a" in path:
            raise RuntimeError("cuBLAS failed with status CUBLAS_STATUS_ALLOC_FAILED")
        return SimpleNamespace(device=device)

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    with patch("huggingface_hub.snapshot_download", side_effect=lambda repo_id, **kw: f"/cache/{repo_id}"):
        model_a, _ = get_model_and_tokenizer("model-a")
        model_b, _ = get_model_and_tokenizer("model-b")

    assert model_a.device == "cpu"
    assert model_b.device == "cuda"
    assert local._cuda_unavailable is False
    assert "model-a" in local._cpu_fallback_models
    assert "model-b" not in local._cpu_fallback_models


def test_concurrent_cuda_failure_during_probe_skips_cuda_construction(monkeypatch):
    created_devices: list[tuple[str, str]] = []

    def probe_while_concurrent_failure():
        local._record_cuda_failure(
            NLLB, RuntimeError("Library cublas64_12.dll is not found"), process_wide=True
        )
        return 1

    def make_translator(path, *, device, compute_type, **kwargs):
        created_devices.append((device, compute_type))
        return SimpleNamespace(device=device)

    fake_ct2 = SimpleNamespace(get_cuda_device_count=probe_while_concurrent_failure, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    with patch("huggingface_hub.snapshot_download", return_value="/cache/nllb"):
        model, _ = get_model_and_tokenizer(NLLB)

    assert model.device == "cpu"
    assert created_devices == [("cpu", "int8")]


@pytest.mark.anyio
async def test_batch_inference_returns_none_for_active_cells_on_terminal_memory_error(monkeypatch):
    monkeypatch.setattr(local.settings, "local_translation_models", NLLB)
    monkeypatch.setattr(local.settings, "local_translation_memory_mb", 1300)

    class BrokenCudaTranslator:
        def translate_batch(self, sources, **options):
            raise RuntimeError("CUDA out of memory")

    def make_translator(path, *, device, compute_type, **kwargs):
        if device == "cuda":
            return BrokenCudaTranslator()
        raise MemoryError("insufficient host memory for CPU translator")

    fake_ct2 = SimpleNamespace(get_cuda_device_count=lambda: 1, Translator=make_translator)
    fake_tf = SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    with patch("huggingface_hub.snapshot_download", return_value="/cache/nllb"):
        rows = await LocalProvider().translate_batch(
            Language("en", "English"),
            [Language("fr", "French"), Language("de", "German")],
            ["Hello", " "],
            TranslationContext(),
            model=NLLB,
        )

    assert rows == [[None, None], ["", ""]]
