"""Provider task failures enter the existing retry/stop path in both interpretation modes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from portal.config import settings
from portal.transcription import aggregator as aggregator_module
from portal.transcription import worker
from portal.transcription.aggregator import CaptionAggregator
from portal.transcription.providers.base import ProviderConfig, TranscriptionProvider


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("phase", ["reader", "inference"])
@pytest.mark.parametrize("stop_during_retry", [False, True])
async def test_task_failure_retries_with_backoff_and_stops_cleanly(
    monkeypatch, caplog, enabled, phase, stop_during_retry
):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", enabled)
    # The delayed meeting report outlives the worker and has its own lifecycle tests.
    monkeypatch.setattr("portal.meeting_analysis.auto.schedule_auto_report", lambda *args: None)
    before = asyncio.all_tasks()
    attempts = []
    closed = []
    aggregators = []
    retry_started, restarted = asyncio.Event(), asyncio.Event()
    never = asyncio.Event()
    queue_type = asyncio.Queue

    class FailingQueue(queue_type):
        def put_nowait(self, value):
            if len(attempts) == 1 and phase == "reader":
                raise OSError("injected reader failure")
            return super().put_nowait(value)

        async def get(self):
            if len(attempts) == 1 and phase == "inference":
                raise OSError("injected inference failure")
            return await super().get()

    async def readexactly(size):
        await asyncio.sleep(0)
        if len(attempts) > 1:
            await never.wait()
        return b"\0" * size

    class Process:
        def __init__(self, *args):
            pass

        async def __aenter__(self):
            attempts.append(asyncio.get_running_loop().time())
            if len(attempts) == 2:
                restarted.set()
            return SimpleNamespace(returncode=None, stdout=SimpleNamespace(readexactly=readexactly))

        async def __aexit__(self, *args):
            closed.append(len(attempts))

    def aggregate(*args, **kwargs):
        instance = CaptionAggregator(*args, **kwargs)
        aggregators.append(instance)
        return instance

    monkeypatch.setattr(asyncio, "Queue", FailingQueue)
    monkeypatch.setattr(worker, "FfmpegProcess", Process)
    monkeypatch.setattr(worker._wh_worker, "enqueue_webhook", AsyncMock())
    monkeypatch.setattr(aggregator_module, "CaptionAggregator", aggregate)
    monkeypatch.setitem(worker.PROVIDERS, "deepgram", TranscriptionProvider())
    session = worker.TranscriptionWorkerSession(
        "review", "en", "review-1-en", AsyncMock(), "deepgram", "fake", ProviderConfig(None), room_id=1
    )
    original_wait = session.stop_event.wait

    async def wait():
        retry_started.set()
        return await original_wait()

    monkeypatch.setattr(session.stop_event, "wait", wait)
    caplog.set_level("INFO", logger=worker.__name__)
    session.start()
    try:
        await asyncio.wait_for(retry_started.wait(), 1)
        assert len(attempts) == 1 and len(closed) == 1
        assert aggregators[0]._closed
        assert "injected " + phase + " failure" in caplog.text
        assert "Retry scheduled (count=1)" in caplog.text
        if not stop_during_retry:
            await asyncio.wait_for(restarted.wait(), 2)
            assert attempts[1] - attempts[0] >= 0.95
        session.stop()
        await asyncio.wait_for(session.wait_until_stopped(), 0.5)
        assert len(attempts) == (1 if stop_during_retry else 2)
        assert len(closed) == len(attempts)
        assert all(aggregate._closed for aggregate in aggregators)
        assert session.state is worker.State.STOPPED
        assert not (asyncio.all_tasks() - before - {asyncio.current_task()})
    finally:
        session.stop()
        await asyncio.wait_for(session.wait_until_stopped(), 1)
