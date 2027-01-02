from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from portal.config import settings
from portal.meeting_analysis import auto
from portal.transcription import process as transcription_process
from portal.transcription import worker as transcription_worker
from portal.transcription.process import FfmpegProcess
from portal.transcription.providers.base import ProviderConfig
from portal.transcription.providers.local import LocalProvider
from portal.transcription.vocabulary import SpeechVocabulary
from portal.transcription.worker import (
    State,
    TranscriptionWorkerSession,
    active_workers,
    start_transcription_worker,
    stop_transcription_worker,
    wait_for_worker_start,
)

_ORIGINAL_FFMPEG_AENTER = FfmpegProcess.__aenter__


@pytest.fixture(autouse=True)
async def clean_registry():
    # Stop all existing tasks instead of just clearing the dict
    for booth_id, session in list(active_workers.items()):
        session.stop()
        await session.wait_until_stopped()
    active_workers.clear()
    yield
    for booth_id, session in list(active_workers.items()):
        session.stop()
        await session.wait_until_stopped()
    active_workers.clear()


@pytest.fixture
def mock_provider():
    provider = MagicMock(spec=LocalProvider)
    provider.run_stream = AsyncMock()
    return provider


@pytest.fixture
def mock_providers(mock_provider):
    providers = {"local": mock_provider, "openai": MagicMock(run_stream=AsyncMock())}
    with patch("portal.transcription.worker.PROVIDERS", providers):
        yield providers


@pytest.fixture(autouse=True)
def mock_ffmpeg_subprocess():
    """
    Patch FfmpegProcess to use a dummy bash sleep command instead of ffmpeg.
    This prevents FileNotFoundError in CI environments where ffmpeg is not installed,
    while still allowing the real __aexit__ cleanup logic to be tested.
    """
    old_cmd = getattr(FfmpegProcess, "__aenter__")

    async def dummy_aenter(self):
        if sys.platform == "win32":
            cmd = [sys.executable, "-c", "import time; time.sleep(1000)"]
            self.process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        else:
            self.process = await asyncio.create_subprocess_exec(
                "bash",
                "-c",
                "sleep 1000",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        self.stderr_task = asyncio.create_task(self._log_stderr())
        return self.process

    try:
        FfmpegProcess.__aenter__ = dummy_aenter
        yield
    finally:
        FfmpegProcess.__aenter__ = old_cmd


@pytest.mark.anyio
@pytest.mark.parametrize("log_level", [logging.DEBUG, logging.WARNING], ids=["debug", "quiet"])
async def test_ffmpeg_stderr_drains_through_invalid_utf8_and_progress(caplog, monkeypatch, log_level):
    booth_id = "ffmpeg-stderr-encoding"
    progress_writes: list[str] = []

    class RecordingProgress(dict[str, float]):
        def __setitem__(self, key: str, value: float) -> None:
            progress_writes.append(key)
            super().__setitem__(key, value)

    monkeypatch.setattr(transcription_process, "audio_progress", RecordingProgress())

    stderr = asyncio.StreamReader()
    stderr.feed_data(b"title: Test\xfftitle\nout_time_us=1000\nwarning: \xfe\nout_time_us=2000\n")
    stderr.feed_eof()
    ffmpeg = FfmpegProcess("rtsp://example.test/floor", "16000", booth_id)
    ffmpeg.process = SimpleNamespace(stderr=stderr)

    with caplog.at_level(log_level, logger="portal.transcription.process"):
        await asyncio.wait_for(ffmpeg._log_stderr(), timeout=1)

    assert progress_writes == [booth_id, booth_id]
    assert stderr.at_eof()
    if log_level == logging.DEBUG:
        assert "title: Test\ufffdtitle" in caplog.text
        assert "out_time_us=2000" in caplog.text


@pytest.mark.anyio
async def test_transcription_worker_cancellation(mock_providers):
    """
    Test that when a task is cancelled midway, the __aexit__ cleanup is still run.
    """
    booth_id = "test_booth_cancel"

    # We will cancel it while it's in run_stream
    async def mock_run_stream(*args, **kwargs):
        await asyncio.sleep(10)

    mock_providers["local"].run_stream = mock_run_stream

    await start_transcription_worker("evt", "fr", booth_id, None, "local", "base", None)

    assert booth_id in active_workers
    worker = active_workers[booth_id]

    # Wait for state to become RUNNING
    for _ in range(10):
        if worker.state == State.RUNNING:
            break
        await asyncio.sleep(0.1)

    assert worker.state == State.RUNNING

    # Stop the worker (cancels the task and drops lock to wait)
    # Stop is an async function, we run it concurrently
    stop_task = asyncio.create_task(stop_transcription_worker(booth_id))

    # Wait for the stop to finish
    await stop_task

    # Verify cleanup
    assert worker.state == State.STOPPED
    assert booth_id not in active_workers


@pytest.mark.anyio
async def test_wait_for_worker_start_is_true_once_ffmpeg_is_up(mock_providers):
    async def idle(*args, **kwargs):
        await asyncio.sleep(10)

    mock_providers["local"].run_stream = idle
    await start_transcription_worker("evt", "fr", "booth_start_ok", None, "local", "base", None)

    assert await wait_for_worker_start("booth_start_ok") is True


@pytest.mark.anyio
async def test_failed_ffmpeg_launch_releases_capacity(monkeypatch):
    monkeypatch.setattr(settings, "max_transcription_workers", 2)

    async def fail_launch(_self):
        raise OSError("ffmpeg executable missing")

    monkeypatch.setattr(FfmpegProcess, "__aenter__", fail_launch)
    config = ProviderConfig(api_key="test")
    for language in ("en", "fr"):
        booth_id = f"event-one-1-{language}"
        assert await start_transcription_worker(
            "event-one", language, booth_id, None, "openai", "whisper-1", config, room_id=1
        )
        session = active_workers[booth_id]
        assert await wait_for_worker_start(booth_id) is False
        with pytest.raises(OSError, match="ffmpeg executable missing"):
            await session.task
        await asyncio.sleep(0)
        assert session.state == State.STOPPED
        assert booth_id not in active_workers

    assert await start_transcription_worker(
        "event-one", "de", "event-one-1-de", None, "openai", "whisper-1", config, room_id=1
    )


@pytest.mark.anyio
async def test_failed_retry_still_schedules_auto_report(monkeypatch, mock_providers):
    booth_id = "event-one-7-fr"
    launches = 0
    scheduled = []

    class RetryProcess:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            nonlocal launches
            launches += 1
            if launches == 2:
                raise OSError("ffmpeg retry failed")
            return object()

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr(transcription_worker, "FfmpegProcess", RetryProcess)
    monkeypatch.setattr(auto, "schedule_auto_report", lambda *args: scheduled.append(args))
    await start_transcription_worker("event-one", "fr", booth_id, None, "local", "base", None, room_id=7)
    session = active_workers[booth_id]
    with pytest.raises(OSError, match="ffmpeg retry failed"):
        await session.task
    await asyncio.sleep(0)

    assert launches == 2
    assert mock_providers["local"].run_stream.await_count == 1
    assert booth_id not in active_workers
    ((room_id, channel_id, captions_running),) = scheduled
    assert (room_id, channel_id, captions_running()) == (7, "fr", False)

    await stop_transcription_worker(booth_id)
    assert len(scheduled) == 1
    active_workers[booth_id] = object()
    try:
        assert captions_running()
    finally:
        active_workers.pop(booth_id)


@pytest.mark.anyio
async def test_wait_for_worker_start_is_false_when_ffmpeg_cannot_be_launched(mock_providers):
    async def no_ffmpeg(self):
        raise FileNotFoundError("ffmpeg")

    FfmpegProcess.__aenter__ = no_ffmpeg  # restored by the mock_ffmpeg_subprocess fixture
    await start_transcription_worker("evt", "fr", "booth_start_bad", None, "local", "base", None)

    assert await wait_for_worker_start("booth_start_bad") is False


@pytest.mark.anyio
async def test_wait_for_worker_start_ignores_a_booth_without_a_worker():
    assert await wait_for_worker_start("booth_without_worker") is True


@pytest.mark.anyio
async def test_transcription_worker_retry_race(mock_providers):
    """
    Simulate an immediate ffmpeg crash at the exact moment a shutdown request is issued.
    Verify the explicit state prevents a retry.
    """
    booth_id = "test_booth_retry_race"

    run_stream_count = 0

    async def mock_run_stream(*args, **kwargs):
        nonlocal run_stream_count
        run_stream_count += 1
        raise Exception("Simulated crash")

    mock_providers["local"].run_stream = mock_run_stream

    await start_transcription_worker("evt", "fr", booth_id, None, "local", "base", None)

    worker = active_workers[booth_id]

    # Wait for the first crash so the stop lands while the worker is in its retry wait, not
    # before ffmpeg has spawned: a fixed short sleep races the subprocess launch under load.
    for _ in range(2000):
        if run_stream_count:
            break
        await asyncio.sleep(0.005)
    await stop_transcription_worker(booth_id)

    assert worker.state == State.STOPPED
    # Should only run once, not retry infinitely
    assert run_stream_count == 1


@pytest.mark.anyio
async def test_transcription_worker_unexpected_exception(mock_providers):
    """
    Force an unexpected exception during the provider stream.
    Verify __aexit__ executes, reaches STOPPED, clears registry, and replacement starts.
    """
    booth_id = "test_booth_exception"

    async def mock_run_stream(*args, **kwargs):
        raise RuntimeError("Unexpected boom")

    mock_providers["local"].run_stream = mock_run_stream

    await start_transcription_worker("evt", "fr", booth_id, None, "local", "base", None)

    worker = active_workers[booth_id]

    # Wait for the crash and retry
    await asyncio.sleep(0.1)

    # Instead of letting it retry forever, stop it
    await stop_transcription_worker(booth_id)

    assert worker.state == State.STOPPED
    assert booth_id not in active_workers

    # Replacement can start
    await start_transcription_worker("evt", "fr", booth_id, None, "local", "base", None)
    assert booth_id in active_workers
    assert active_workers[booth_id].state == State.STARTING


# How long a glossary test waits for the provider to be called before failing, instead of a fixed sleep.
PROVIDER_WAIT = 5.0


def streaming_provider(seen_configs: list, called: asyncio.Event):
    """A ``run_stream`` that records its config, says it was called, then streams until stopped."""

    async def run_stream(process, language, model, config, *args):
        seen_configs.append(config)
        called.set()
        await asyncio.sleep(1000)

    return run_stream


@pytest.mark.anyio
async def test_glossary_terms_are_looked_up_once_and_reach_every_retry(mock_providers):
    """The event glossary is read when the worker starts, not on each ffmpeg retry (#1164)."""
    booth_id = "test_booth_glossary"
    seen_configs = []
    retried = asyncio.Event()

    async def mock_run_stream(process, language, model, config, *args):
        seen_configs.append(config)
        if len(seen_configs) >= 2:
            retried.set()
        raise RuntimeError("force a retry")

    mock_providers["local"].run_stream = mock_run_stream
    lookup = AsyncMock(return_value=SpeechVocabulary(("MediaMTX", "Eventyay"), ("MediaMTX", "Eventyay")))
    original = ProviderConfig(api_key=None)

    with patch("portal.transcription.worker.load_speech_vocabulary", lookup):
        await start_transcription_worker("evt", "fr", booth_id, None, "local", "base", original, room_id=5)
        # The worker waits one second between retries: wait for the second call, not a fixed time.
        await asyncio.wait_for(retried.wait(), PROVIDER_WAIT)
        await stop_transcription_worker(booth_id)

    lookup.assert_awaited_once_with("evt", 5, "fr")
    assert len(seen_configs) >= 2
    assert all(config.terms == ("MediaMTX", "Eventyay") for config in seen_configs)
    # The caller's config is not changed under it.
    assert original.terms == ()


@pytest.mark.anyio
async def test_without_glossary_terms_the_provider_gets_the_callers_config(mock_providers):
    booth_id = "test_booth_no_glossary"
    seen_configs = []
    called = asyncio.Event()
    mock_providers["local"].run_stream = streaming_provider(seen_configs, called)
    original = ProviderConfig(api_key="key")

    with patch("portal.transcription.worker.load_speech_vocabulary", AsyncMock(return_value=SpeechVocabulary())):
        await start_transcription_worker("evt", "fr", booth_id, None, "local", "base", original, room_id=5)
        await asyncio.wait_for(called.wait(), PROVIDER_WAIT)
        await stop_transcription_worker(booth_id)

    assert seen_configs == [original]
    assert seen_configs[0] is original


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["openai", "nvidia", "atlascloud", "deepgram", "elevenlabs"])
async def test_cloud_providers_get_the_scoped_vocabulary(mock_providers, provider):
    booth_id = "test_booth_cloud_glossary"
    seen_configs = []
    called = asyncio.Event()
    mock_providers[provider] = MagicMock(run_stream=streaming_provider(seen_configs, called))
    lookup = AsyncMock(return_value=SpeechVocabulary(("MediaMTX",), ("MediaMTX",), ("MediaMTX",)))
    original = ProviderConfig(api_key="key")

    with patch("portal.transcription.worker.load_speech_vocabulary", lookup):
        await start_transcription_worker("evt", "fr", booth_id, None, provider, "base", original, room_id=5)
        await asyncio.wait_for(called.wait(), PROVIDER_WAIT)
        await stop_transcription_worker(booth_id)

    lookup.assert_awaited_once_with("evt", 5, "fr")
    assert seen_configs[0].vocabulary.spellings == ("MediaMTX",)
    assert original.vocabulary is None


@pytest.mark.anyio
async def test_a_failing_glossary_lookup_does_not_stop_the_worker(mock_providers):
    """A broken glossary read means captions without terms, not a dead caption worker (#1164)."""
    booth_id = "test_booth_glossary_error"
    seen_configs = []
    called = asyncio.Event()
    mock_providers["local"].run_stream = streaming_provider(seen_configs, called)
    broken_lookup = AsyncMock(side_effect=TypeError("a bug in the glossary lookup"))

    with patch("portal.transcription.vocabulary._lookup_terms", broken_lookup):
        await start_transcription_worker(
            "evt", "fr", booth_id, None, "local", "base", ProviderConfig(api_key=None), room_id=5
        )
        await asyncio.wait_for(called.wait(), PROVIDER_WAIT)
        session = active_workers[booth_id]
        assert session.state == State.RUNNING
        await stop_transcription_worker(booth_id)

    # The lookup really ran and failed; a worker that skipped it would also end up with no terms.
    broken_lookup.assert_awaited_once_with("evt", 5, "fr")
    assert [config.terms for config in seen_configs] == [()]


@pytest.mark.anyio
async def test_an_unknown_provider_name_falls_back_to_whisper_with_the_glossary(mock_providers):
    """A provider name that is not known runs local Whisper, so it gets the glossary too (#1164)."""
    booth_id = "test_booth_unknown_provider"
    seen_configs = []
    called = asyncio.Event()
    mock_providers["local"].run_stream = streaming_provider(seen_configs, called)
    lookup = AsyncMock(return_value=SpeechVocabulary(("MediaMTX",), ("MediaMTX",), ("MediaMTX",)))

    with patch("portal.transcription.worker.load_speech_vocabulary", lookup):
        await start_transcription_worker(
            "evt", "fr", booth_id, None, "retired-provider", "base", ProviderConfig(api_key=None), room_id=5
        )
        await asyncio.wait_for(called.wait(), PROVIDER_WAIT)
        await stop_transcription_worker(booth_id)

    lookup.assert_awaited_once_with("evt", 5, "fr")
    assert [config.terms for config in seen_configs] == [("MediaMTX",)]


@pytest.mark.anyio
async def test_a_session_stopped_before_it_runs_skips_the_glossary_lookup(mock_providers):
    """stop() before the loop starts cannot cancel it, so the loop must not wait on the database (#1164)."""
    lookup = AsyncMock(return_value=SpeechVocabulary(("MediaMTX",), ("MediaMTX",), ("MediaMTX",)))
    session = TranscriptionWorkerSession(
        "evt", "fr", "test_booth_stopped_early", None, "local", "base", ProviderConfig(api_key=None), room_id=5
    )
    session.stop()

    with patch("portal.transcription.worker.load_speech_vocabulary", lookup):
        await asyncio.wait_for(session._run_loop(), PROVIDER_WAIT)

    lookup.assert_not_awaited()
    assert session.state == State.STOPPED
    mock_providers["local"].run_stream.assert_not_called()


@pytest.mark.anyio
async def test_serialized_replacement(mock_providers):
    """
    Assert that for a given booth_id, the number of active transcription sessions/process groups
    must never exceed one.
    """
    booth_id = "test_booth_serialize"
    old_worker = None

    async def mock_run_stream(*args, **kwargs):
        # The key assertion: if this is the replacement worker running its stream,
        # the old worker MUST be completely stopped.
        if old_worker is not None and active_workers[booth_id] is not old_worker:
            assert old_worker.state == State.STOPPED
        await asyncio.sleep(0.5)

    mock_providers["local"].run_stream = mock_run_stream

    # Start first
    await start_transcription_worker("evt", "fr", booth_id, None, "local", "base", None)
    old_worker = active_workers[booth_id]

    # Wait for it to be running
    await asyncio.sleep(0.1)

    # Concurrently stop and start
    stop_task = asyncio.create_task(stop_transcription_worker(booth_id))

    # Wait a tiny bit so stop_task begins execution and marks it STOPPING
    await asyncio.sleep(0.01)

    # Now start another replacement concurrently.
    # Because of our strict serialization, this must wait for stop_task to finish
    # tearing down the old worker before it spawns a new one.
    start_task = asyncio.create_task(start_transcription_worker("evt", "fr", booth_id, None, "local", "base", None))

    # Wait for both
    await stop_task
    await start_task

    assert old_worker.state == State.STOPPED

    new_worker = active_workers[booth_id]
    assert new_worker is not old_worker
    assert new_worker.state != State.STOPPED

    # Cleanup
    await stop_transcription_worker(booth_id)


@pytest.mark.anyio
@pytest.mark.skipif(
    sys.platform == "win32", reason="Process group and grandchild signal propagation tests require POSIX"
)
async def test_real_subprocess_integration():
    """
    Integration test using a real lightweight subprocess to verify
    start_new_session=True puts the process in its own group
    SIGTERM via os.killpg() kills descendant processes (grandchildren), not only the direct child
    SIGKILL escalation functions properly at the Unix process level
    """
    booth_id = "integration_booth"

    old_cmd = getattr(FfmpegProcess, "__aenter__")

    async def mock_aenter(self):
        # The bash script spawns a grandchild (sleep 1000) and prints its PID to stdout.
        # We read that PID before cleanup so we can explicitly assert it is dead afterward.
        bash_script = "sleep 1000 & echo $!; wait"
        self.process = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            bash_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self.stderr_task = asyncio.create_task(self._log_stderr())
        return self.process

    try:
        FfmpegProcess.__aenter__ = mock_aenter

        proc_manager = FfmpegProcess("dummy", "16000", booth_id)
        process = await proc_manager.__aenter__()

        assert process is not None
        assert process.pid > 0

        # Read the grandchild PID that bash printed to stdout
        grandchild_pid_line = await asyncio.wait_for(process.stdout.readline(), timeout=2.0)
        grandchild_pid = int(grandchild_pid_line.strip())
        assert grandchild_pid > 0, "Bash must have printed the grandchild PID"

        # Confirm grandchild is currently alive before cleanup
        os.kill(grandchild_pid, 0)  # raises ProcessLookupError if not alive

        # Trigger cleanup — os.killpg() must kill the entire process group
        await proc_manager.__aexit__(None, None, None)

        # Assert the direct child (bash) is dead
        assert process.returncode is not None, "bash process must have exited"

        # Assert the grandchild (sleep 1000) is ALSO dead —
        # this is the key invariant: process-group signals reach descendants.
        # We poll for up to 1 second to allow the kernel to reap the process.
        for _ in range(10):
            try:
                os.kill(grandchild_pid, 0)
                await asyncio.sleep(0.1)
            except ProcessLookupError:
                break  # Expected: grandchild was terminated by process group signal
        else:
            pytest.fail(f"Grandchild process {grandchild_pid} is still alive after process-group cleanup")

    finally:
        FfmpegProcess.__aenter__ = old_cmd


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform == "win32", reason="Bash signal trapping is POSIX-only")
async def test_escalation_zombie():
    """
    Mock the subprocess to ignore SIGTERM, forcing SIGKILL escalation.
    """
    booth_id = "zombie_booth"

    async def mock_aenter(self):
        # trap SIGTERM so it doesn't die, forcing timeout -> SIGKILL
        bash_script = "trap '' SIGTERM; sleep 1000"
        self.process = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            bash_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self.stderr_task = asyncio.create_task(self._log_stderr())
        return self.process

    # We patch the instance instead of pydantic Settings

    old_cmd = getattr(FfmpegProcess, "__aenter__")
    try:
        FfmpegProcess.__aenter__ = mock_aenter
        proc_manager = FfmpegProcess("dummy", "16000", booth_id)
        proc_manager.termination_timeout = 0.5

        process = await proc_manager.__aenter__()

        # Exiting should hit the 0.5s timeout on SIGTERM, then escalate to SIGKILL
        await proc_manager.__aexit__(None, None, None)

        # The process should be dead because SIGKILL cannot be trapped
        assert process.returncode is not None

    finally:
        FfmpegProcess.__aenter__ = old_cmd


@pytest.mark.anyio
async def test_ffmpeg_process_cleanup_cross_platform():
    """
    Verify that FfmpegProcess cleans up subprocesses across all platforms
    (including Windows) without AttributeError: killpg.
    """
    booth_id = "test_cleanup_cross_platform"
    proc_manager = FfmpegProcess("dummy", "16000", booth_id)
    process = await proc_manager.__aenter__()

    assert process is not None
    assert process.returncode is None

    # Exiting context manager must terminate the process
    await proc_manager.__aexit__(None, None, None)

    assert process.returncode is not None


@pytest.mark.anyio
async def test_ffmpeg_process_aenter_start_new_session_platform():
    """
    Verify production FfmpegProcess.__aenter__ conditionally sets start_new_session=True
    on POSIX and omits start_new_session on Windows.
    """
    mock_proc = MagicMock()
    mock_proc.pid = 9999
    mock_proc.stderr.readline = AsyncMock(return_value=b"")

    with patch(
        "portal.transcription.process.asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=mock_proc),
    ) as mock_exec:
        proc_manager = FfmpegProcess("rtsp://dummy/stream", "16000", "test_booth")

        # 1. POSIX platforms: start_new_session must be True
        with (
            patch.object(FfmpegProcess, "_log_stderr", new=AsyncMock()),
            patch("portal.transcription.process._IS_WINDOWS", False),
        ):
            await _ORIGINAL_FFMPEG_AENTER(proc_manager)
            assert mock_exec.call_args.kwargs.get("start_new_session") is True
            if proc_manager.stderr_task:
                proc_manager.stderr_task.cancel()

        # 2. Windows: start_new_session must be omitted
        mock_exec.reset_mock()
        with (
            patch.object(FfmpegProcess, "_log_stderr", new=AsyncMock()),
            patch("portal.transcription.process._IS_WINDOWS", True),
        ):
            await _ORIGINAL_FFMPEG_AENTER(proc_manager)
            assert "start_new_session" not in mock_exec.call_args.kwargs
            if proc_manager.stderr_task:
                proc_manager.stderr_task.cancel()


@pytest.mark.anyio
async def test_kill_windows_tree_invokes_taskkill():
    """
    Verify _kill_windows_tree constructs proper taskkill command with /F /T,
    falling back to direct kill if needed.
    """
    proc_manager = FfmpegProcess("dummy", "16000", "test_taskkill")
    mock_proc = MagicMock()
    mock_proc.pid = 5432
    mock_proc.kill = MagicMock()
    proc_manager.process = mock_proc

    mock_exec_proc = MagicMock()
    mock_exec_proc.wait = AsyncMock(return_value=0)

    with patch(
        "portal.transcription.process.asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=mock_exec_proc),
    ) as mock_exec:
        await proc_manager._kill_windows_tree()
        mock_exec.assert_called_once_with(
            "taskkill",
            "/F",
            "/PID",
            "5432",
            "/T",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        mock_proc.kill.assert_called_once()


@pytest.mark.anyio
async def test_kill_windows_tree_reports_nonzero_exit(caplog):
    """
    Verify _kill_windows_tree reports a failed process-tree teardown when the
    taskkill subprocess exits with an unexpected nonzero return code, while ignoring
    benign exit code 128 (process already exited).
    """
    proc_manager = FfmpegProcess("dummy", "16000", "test_taskkill_failure")
    mock_proc = MagicMock()
    mock_proc.pid = 7777
    mock_proc.kill = MagicMock()
    proc_manager.process = mock_proc

    mock_exec_proc = MagicMock()
    mock_exec_proc.wait = AsyncMock(return_value=1)

    with (
        caplog.at_level(logging.WARNING, logger="portal.transcription.process"),
        patch(
            "portal.transcription.process.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=mock_exec_proc),
        ),
    ):
        await proc_manager._kill_windows_tree()

    messages = [record.getMessage() for record in caplog.records]
    assert any("taskkill" in msg and "exit code 1" in msg for msg in messages), (
        f"expected nonzero taskkill failure report, got: {messages}"
    )
    mock_proc.kill.assert_called_once()

    # Verify exit code 128 (process not found / already dead) logs no warning
    caplog.clear()
    mock_proc.kill.reset_mock()
    mock_exec_proc.wait = AsyncMock(return_value=128)
    with (
        caplog.at_level(logging.WARNING, logger="portal.transcription.process"),
        patch(
            "portal.transcription.process.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=mock_exec_proc),
        ),
    ):
        await proc_manager._kill_windows_tree()

    warning_messages = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert not warning_messages, f"expected no warning for exit code 128, got: {warning_messages}"
    mock_proc.kill.assert_called_once()


def _fake_kill_proc():
    proc = MagicMock()
    proc.wait = AsyncMock(return_value=0)
    return proc


def _cleanup_stub_process(returncode=None, wait=None):
    proc = MagicMock()
    proc.pid = 4242
    proc.returncode = returncode
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    proc.wait = wait if wait is not None else AsyncMock(return_value=0)
    return proc


@pytest.mark.anyio
async def test_perform_cleanup_routes_to_windows_tree_on_win32(monkeypatch):
    """With _IS_WINDOWS == True, cleanup must route to _kill_windows_tree.

    Patching _IS_WINDOWS lets this branch be exercised on POSIX CI too.
    """
    monkeypatch.setattr("portal.transcription.process._IS_WINDOWS", True)

    fp = FfmpegProcess("dummy", "16000", "route-win32")
    fp.process = _cleanup_stub_process(returncode=None)
    fp.stderr_task = None

    with (
        patch(
            "portal.transcription.process.asyncio.create_subprocess_exec", new=AsyncMock(return_value=_fake_kill_proc())
        ),
        patch.object(FfmpegProcess, "_kill_windows_tree", new=AsyncMock()) as kill_tree,
    ):
        await fp._perform_cleanup()

    kill_tree.assert_awaited_once()


@pytest.mark.anyio
async def test_perform_cleanup_escalates_to_forced_windows_kill_on_timeout(monkeypatch):
    """When ffmpeg ignores termination, Windows cleanup must call _kill_windows_tree on timeout."""
    monkeypatch.setattr("portal.transcription.process._IS_WINDOWS", True)

    fp = FfmpegProcess("dummy", "16000", "escalate-win32")
    fp.termination_timeout = 0.01
    fp.process = _cleanup_stub_process(
        returncode=None,
        wait=AsyncMock(side_effect=[asyncio.TimeoutError(), 0]),
    )
    fp.stderr_task = None

    with (
        patch(
            "portal.transcription.process.asyncio.create_subprocess_exec", new=AsyncMock(return_value=_fake_kill_proc())
        ),
        patch.object(FfmpegProcess, "_kill_windows_tree", new=AsyncMock()) as kill_tree,
    ):
        await fp._perform_cleanup()

    assert kill_tree.await_count == 2


@pytest.mark.anyio
async def test_kill_windows_tree_tolerates_already_exited_process():
    """If the process is reaped while taskkill runs, the fallback must not raise."""
    fp = FfmpegProcess("dummy", "16000", "reaped-fallback")
    proc = MagicMock()
    proc.pid = 4242
    proc.kill = MagicMock(side_effect=ProcessLookupError())
    fp.process = proc

    with patch(
        "portal.transcription.process.asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=_fake_kill_proc()),
    ):
        # Must not raise.
        await fp._kill_windows_tree()

    proc.kill.assert_called_once()


@pytest.mark.anyio
async def test_perform_cleanup_does_not_propagate_when_process_exits_during_cleanup(monkeypatch):
    """Regression: a process reaped mid-cleanup must not let ProcessLookupError escape.

    Simulates deterministic subprocess paths so this runs on POSIX CI as well.
    """
    monkeypatch.setattr("portal.transcription.process._IS_WINDOWS", True)

    fp = FfmpegProcess("dummy", "16000", "race-regression")
    fp.termination_timeout = 0.01

    # Graceful: exits during the clean wait.
    fp.process = _cleanup_stub_process(
        returncode=None,
        wait=AsyncMock(return_value=0),
    )
    fp.process.kill = MagicMock(side_effect=ProcessLookupError())
    fp.stderr_task = None
    with patch(
        "portal.transcription.process.asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=_fake_kill_proc()),
    ):
        await fp._perform_cleanup()

    # Escalated: times out, then the forced fallback finds the process already gone.
    fp2 = FfmpegProcess("dummy", "16000", "race-regression-forced")
    fp2.termination_timeout = 0.01
    fp2.process = _cleanup_stub_process(
        returncode=None,
        wait=AsyncMock(side_effect=[asyncio.TimeoutError(), 0]),
    )
    fp2.process.kill = MagicMock(side_effect=ProcessLookupError())
    fp2.stderr_task = None
    with patch(
        "portal.transcription.process.asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=_fake_kill_proc()),
    ):
        await fp2._perform_cleanup()


@pytest.mark.anyio
async def test_perform_cleanup_swallows_process_lookup_error(monkeypatch):
    """The outer guard must absorb ProcessLookupError so it cannot reach the worker loop.

    This is the protection the reviewer asked about: even if the Windows tree helper
    (or os.killpg on POSIX) raises because the process was already reaped, cleanup
    must complete without unwinding into the transcription worker.
    """
    monkeypatch.setattr("portal.transcription.process._IS_WINDOWS", True)

    fp = FfmpegProcess("dummy", "16000", "outer-guard")
    fp.process = _cleanup_stub_process(returncode=None, wait=AsyncMock(return_value=0))
    fp.stderr_task = None

    with patch.object(FfmpegProcess, "_kill_windows_tree", new=AsyncMock(side_effect=ProcessLookupError())):
        # Must not raise.
        await fp._perform_cleanup()
