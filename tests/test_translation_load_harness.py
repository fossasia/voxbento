"""The translation load-test harness (#1187) in a configuration small enough for CI."""

from __future__ import annotations

import asyncio
from collections import Counter
from unittest.mock import AsyncMock, patch

import pytest
from translation_load_harness import (
    DROPPED,
    FAILED,
    MISSING,
    PROVIDER,
    TRANSLATED,
    ChannelReport,
    LoadConfig,
    LoadReport,
    main,
    percentile,
    release_schedulers,
    render,
    run_load_test,
    summarise,
)

from portal import database, youtube_captions
from portal.translations import worker as worker_module
from portal.websockets import manager


@pytest.mark.anyio
async def test_run_leaves_the_process_as_it_found_it():
    """The previous database engine and the real managers come back, and no worker state is left."""
    engine, factory = object(), object()
    real_tts, real_listeners = manager.tts_manager, manager.listener_manager

    with (
        patch.object(database, "_engine", engine),
        patch.object(database, "_async_session_factory", factory),
        patch.object(youtube_captions, "offer") as offer,
    ):
        report = await run_load_test(LoadConfig(rooms=1, languages=(2,), segments=2, interval=0.01, latency=0))

        assert database._engine is engine
        assert database._async_session_factory is factory

    assert report.total(TRANSLATED) == 4
    assert manager.tts_manager is real_tts
    assert manager.listener_manager is real_listeners
    offer.assert_not_called()  # fake translations never reach a YouTube caption track
    assert not [key for key in worker_module.SCHEDULERS if key[0] == PROVIDER]


def test_release_schedulers_only_removes_the_harness_ones():
    """Schedulers for real providers are left alone."""
    harness = (PROVIDER, "")
    local = ("local", "nllb-200-distilled-600M")
    schedulers = {harness: object(), local: object()}

    with patch.object(worker_module, "SCHEDULERS", schedulers):
        release_schedulers()

    assert list(schedulers) == [local]


def test_worker_state_and_database_attributes_exist():
    """Tracked worker state dictionaries and database engine attributes exist."""
    assert hasattr(database, "_engine"), "_engine missing from database module"
    assert hasattr(database, "_async_session_factory"), "_async_session_factory missing from database module"
    assert hasattr(worker_module, "SCHEDULERS"), "SCHEDULERS missing from worker module"
    assert isinstance(worker_module.SCHEDULERS, dict)
    assert hasattr(worker_module, "reset_worker_state")


def test_worker_reset_hook():
    """The worker's reset hook clears only the matching prefix when given, or all state."""
    worker_module.reset_worker_state()
    try:
        worker_module.SCHEDULERS[("load-abc-1", "m1")] = object()  # type: ignore[assignment]
        worker_module.SCHEDULERS[("load-abcd-1", "m2")] = object()  # type: ignore[assignment]
        worker_module.SCHEDULERS[("pycon-1", "m3")] = object()  # type: ignore[assignment]

        worker_module.reset_worker_state("load-abc-")
        assert ("load-abc-1", "m1") not in worker_module.SCHEDULERS
        assert ("load-abcd-1", "m2") in worker_module.SCHEDULERS
        assert ("pycon-1", "m3") in worker_module.SCHEDULERS

        worker_module.reset_worker_state()
        assert not worker_module.SCHEDULERS
    finally:
        worker_module.reset_worker_state()


def test_report_has_a_column_for_translations_that_got_no_answer():
    """Missing answers are counted on their own, not folded into failures."""
    rooms = [(7, ["fr"])]
    channels, reasons = summarise(
        rooms,
        3,
        {(7, 1): "one", (7, 2): "two", (7, 3): "three"},
        {(7, 1): 0.0, (7, 2): 0.0, (7, 3): 0.0},
        {("one", "fr"): (0.1, 0.2), ("two", "fr"): (0.1, 0.2)},
        {(7, "fr", 1): None, (7, "fr", 2): "pipeline_failed"},
    )
    report = LoadReport(LoadConfig(rooms=1), channels, 1.0, 1, reasons, 0)

    markdown = render(report, markdown=True)

    assert "| channel | sent | translated | dropped | failed | missing |" in markdown
    assert "| room 1 fr | 3 | 1 | 0 | 1 | 1 |" in markdown


@pytest.mark.anyio
async def test_every_translation_is_accounted_for_per_channel():
    """Each room gets its own channels, and every segment sent into one comes back translated."""
    config = LoadConfig(rooms=2, languages=(1, 3), segments=4, interval=0.02, latency=0.01, jitter=0, capacity=0)

    report = await run_load_test(config)

    assert [(c.room, c.language) for c in report.channels] == [
        (1, "fr"),
        (2, "fr"),
        (2, "es"),
        (2, "de"),
    ]
    for channel in report.channels:
        assert channel.sent == 4
        assert channel.outcomes[TRANSLATED] == 4
        assert len(channel.start_lag) == 4
        assert len(channel.inference) == 4
        assert all(value >= 0 for value in channel.start_lag)
    assert report.errors == 0
    assert report.total(MISSING) == 0
    assert report.peak_in_flight >= 1


@pytest.mark.anyio
async def test_queueing_shows_up_as_start_lag():
    """Segments that arrive faster than the engine answers wait, and the wait is reported as lag."""
    latency = 0.05
    config = LoadConfig(rooms=1, languages=(2,), segments=6, interval=0.001, latency=latency, jitter=0, capacity=1)

    report = await run_load_test(config)

    assert [c.outcomes[TRANSLATED] for c in report.channels] == [6, 6]
    # Twelve calls through an engine that serves one at a time take at least twelve latencies.
    assert report.wall_time >= 12 * latency
    # The worker lets two calls per channel start at once, so later segments wait their turn.
    assert max(lag for c in report.channels for lag in c.start_lag) >= latency
    assert report.peak_in_flight <= 4
    assert report.errors == 0


def test_summarise_sorts_each_translation_by_outcome():
    """Translated, dropped (never reached the engine), failed (reached it) and missing (no answer)."""
    rooms = [(7, ["fr", "es"])]
    texts = {(7, 1): "one", (7, 2): "two"}
    arrivals = {(7, 1): 10.0, (7, 2): 11.0}
    calls = {
        ("one", "fr"): (10.5, 11.0),
        ("two", "fr"): (12.0, 12.5),
        ("one", "es"): (10.25, 10.75),
    }
    first_bundles = {
        (7, "fr", 1): None,
        (7, "fr", 2): "pipeline_failed",
        (7, "es", 1): None,
        # (7, "es", 2) never got a bundle.
    }

    channels, reasons = summarise(rooms, 2, texts, arrivals, calls, first_bundles)

    fr, es = channels
    assert (fr.label, es.label) == ("room 1 fr", "room 1 es")
    assert fr.outcomes == {TRANSLATED: 1, FAILED: 1}
    assert fr.start_lag == [0.5, 1.0]
    assert fr.inference == [0.5]
    assert es.outcomes == {TRANSLATED: 1, MISSING: 1}
    assert reasons == {"pipeline_failed": 1}

    first_bundles[(7, "es", 2)] = "pipeline_failed"
    _, es = summarise(rooms, 2, texts, arrivals, calls, first_bundles)[0]
    assert es.outcomes == {TRANSLATED: 1, DROPPED: 1}
    assert es.start_lag == [0.25]  # a dropped translation has no engine call, so no lag


@pytest.mark.anyio
async def test_report_renders_as_text_and_markdown():
    """Rows per channel, then per language over all rooms, then the total."""
    report = await run_load_test(
        LoadConfig(rooms=2, languages=(2, 1), segments=2, interval=0.01, latency=0, jitter=0, capacity=0)
    )

    text = render(report)
    labels = [line.split("  ")[0] for line in text.splitlines() if line.startswith(("room ", "fr,", "es,", "all "))]
    assert labels == ["room 1 fr", "room 1 es", "room 2 fr", "fr, all rooms", "es, all rooms", "all"]

    markdown = render(report, markdown=True)
    assert "| channel | sent | translated | dropped | failed |" in markdown
    assert "| room 1 fr | 2 | 2 | 0 | 0 |" in markdown
    assert "| fr, all rooms | 4 | 4 | 0 | 0 |" in markdown
    assert "| es, all rooms | 2 | 2 | 0 | 0 |" in markdown
    assert "| all | 6 | 6 | 0 | 0 |" in markdown


def test_command_line_prints_a_report(capsys):
    """The command line runs a test and prints the Markdown table."""
    exit_code = main(
        ["--rooms", "1", "--languages", "1", "--segments", "2", "--interval", "0.01", "--latency", "0", "--markdown"]
    )

    assert exit_code == 0
    assert "| room 1 fr | 2 | 2 | 0 | 0 |" in capsys.readouterr().out


def test_command_line_fails_on_dropped_failed_or_missing(capsys):
    """The command line exits 1 when any translation is dropped, failed, missing, or errors."""
    fake_config = LoadConfig(rooms=1, languages=(1,), segments=1, interval=0.01, latency=0)

    # 1. Dropped
    channel_dropped = ChannelReport(room=1, language="fr", sent=1, outcomes=Counter({DROPPED: 1}))
    report_dropped = LoadReport(fake_config, [channel_dropped], 0.1, 1, Counter(), 0)

    with patch("translation_load_harness.run_load_test", new=AsyncMock(return_value=report_dropped)):
        assert main(["--rooms", "1", "--languages", "1", "--segments", "1"]) == 1

    # 2. Failed
    channel_failed = ChannelReport(room=1, language="fr", sent=1, outcomes=Counter({FAILED: 1}))
    report_failed = LoadReport(fake_config, [channel_failed], 0.1, 1, Counter({"pipeline_failed": 1}), 0)

    with patch("translation_load_harness.run_load_test", new=AsyncMock(return_value=report_failed)):
        assert main(["--rooms", "1", "--languages", "1", "--segments", "1"]) == 1

    # 3. Missing
    channel_missing = ChannelReport(room=1, language="fr", sent=1, outcomes=Counter({MISSING: 1}))
    report_missing = LoadReport(fake_config, [channel_missing], 0.1, 1, Counter(), 0)

    with patch("translation_load_harness.run_load_test", new=AsyncMock(return_value=report_missing)):
        assert main(["--rooms", "1", "--languages", "1", "--segments", "1"]) == 1

    # 4. Errors escaping handle_translation
    channel_ok = ChannelReport(room=1, language="fr", sent=1, outcomes=Counter({TRANSLATED: 1}))
    report_errors = LoadReport(fake_config, [channel_ok], 0.1, 1, Counter(), 1)

    with patch("translation_load_harness.run_load_test", new=AsyncMock(return_value=report_errors)):
        assert main(["--rooms", "1", "--languages", "1", "--segments", "1"]) == 1

    # 5. Allow-loss flag allows dropped/failed but still rejects missing and errors
    with patch("translation_load_harness.run_load_test", new=AsyncMock(return_value=report_dropped)):
        assert main(["--rooms", "1", "--languages", "1", "--segments", "1", "--allow-loss"]) == 0

    with patch("translation_load_harness.run_load_test", new=AsyncMock(return_value=report_failed)):
        assert main(["--rooms", "1", "--languages", "1", "--segments", "1", "--allow-loss"]) == 0

    with patch("translation_load_harness.run_load_test", new=AsyncMock(return_value=report_missing)):
        assert main(["--rooms", "1", "--languages", "1", "--segments", "1", "--allow-loss"]) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"rooms": 0},
        {"languages": ()},
        {"languages": (0,)},
        {"languages": (13,)},
        {"segments": 0},
        {"interval": 0},
        {"interval": float("inf")},
        {"latency": -1},
        {"jitter": 1},
        {"capacity": -1},
    ],
)
def test_config_rejects_impossible_values(overrides):
    """A run that could not make sense is refused before anything starts."""
    with pytest.raises(ValueError):
        LoadConfig(**overrides)


def test_percentile_uses_nearest_rank():
    """Percentiles pick a measured value (nearest rank), never an interpolated one."""
    assert percentile([], 0.5) is None
    assert percentile([3.0], 0.95) == 3.0
    assert percentile([4.0, 1.0, 3.0, 2.0], 0.5) == 2.0
    assert percentile([float(n) for n in range(1, 21)], 0.95) == 19.0


@pytest.mark.anyio
async def test_multi_target_batch_uses_one_call_per_segment_without_losing_results():
    config = LoadConfig(
        rooms=2,
        languages=(1, 4),
        segments=3,
        interval=0.01,
        latency=0.01,
        jitter=0,
        capacity=1,
        multi_target_batch=True,
    )
    report = await run_load_test(config)
    assert report.engine_calls == 6
    assert report.total(TRANSLATED) == 15
    assert report.total(MISSING) == 0 and report.errors == 0
    assert report.peak_in_flight == 1
