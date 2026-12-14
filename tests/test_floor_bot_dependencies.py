from __future__ import annotations

import json
import math
import re
import shlex
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import floor_bot_container_smoke as smoke
import pytest
from floor_bot_container_smoke import assert_fixture_tone

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "floor-bot"))

from bot import EmptyRoomTracker, empty_room_grace_seconds  # noqa: E402


def assert_playwright_sdk_installs_chromium(dockerfile: str) -> None:
    """Require a pinned SDK to install only the browser it will launch."""
    instructions = [
        line.strip()
        for line in dockerfile.replace("\\\n", " ").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    images = [line.split(maxsplit=1)[1] for line in instructions if line.upper().startswith("FROM ")]
    assert images == ["python:3.12-slim-bookworm"], "Use the slim Python base instead of the all-browser image"

    sdk_pins = re.findall(r"\\bpip\\s+install\\s+(?:--no-cache-dir\\s+)?playwright==([\\d.]+)", dockerfile)
    assert len(sdk_pins) == 1, "Expected one exact Playwright Python SDK pin"
    assert re.search(r"\\bplaywright\\s+install\\s+--with-deps\\s+chromium\\b", dockerfile), (
        "Install Chromium using the same pinned Playwright SDK; do not download every browser"
    )


def test_floor_bot_installs_pinned_playwright_and_chromium() -> None:
    """The SDK itself installs Chromium, so browser and SDK versions cannot drift."""
    dockerfile = (Path(__file__).resolve().parents[1] / "floor-bot/Dockerfile").read_text()
    assert_playwright_sdk_installs_chromium(dockerfile)


@pytest.mark.parametrize(
    "install",
    [
        "RUN pip install playwright && playwright install --with-deps chromium",
        "RUN pip install playwright==1.66.0",
        "RUN pip install playwright==1.66.0 && playwright install --with-deps",
        "RUN pip install playwright==1.66.0 && playwright install chromium",
    ],
)
def test_floor_bot_rejects_unpinned_or_unbounded_browser_installs(install: str) -> None:
    """Reject unpinned SDKs and installs that omit Chromium-only selection."""
    dockerfile = "FROM python:3.12-slim-bookworm\\n" + install
    with pytest.raises(AssertionError):
        assert_playwright_sdk_installs_chromium(dockerfile)


@pytest.mark.parametrize("frequency", [0, 440, 880])
def test_audio_check_requires_fixture_frequency(frequency: int) -> None:
    """Accept the fixture tone while rejecting silence and another steady tone."""
    samples = [int(8000 * math.sin(2 * math.pi * frequency * index / 16000)) for index in range(32000)]
    audio = struct.pack(f"<{len(samples)}h", *samples)
    if frequency == 440:
        assert_fixture_tone(audio)
    else:
        with pytest.raises(AssertionError):
            assert_fixture_tone(audio)


@pytest.mark.parametrize("kind", ["spike", "brief_tone", "constant", "short_capture"])
def test_audio_check_rejects_transients_and_invalid_captures(kind: str) -> None:
    """Prevent startup noise or incomplete recordings from declaring audio healthy."""
    samples = [0] * 32000
    if kind == "spike":
        samples[0] = 32767
    elif kind == "brief_tone":
        samples[:4000] = [int(8000 * math.sin(2 * math.pi * 440 * index / 16000)) for index in range(4000)]
    elif kind == "constant":
        samples = [8000] * 32000
    else:
        samples = samples[:4000]
    with pytest.raises(AssertionError):
        assert_fixture_tone(struct.pack(f"<{len(samples)}h", *samples))


def test_rtsp_capture_recovers_after_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow initial reader must not fail the smoke before the publisher is ready."""
    clock = [0.0]
    calls = []

    def run(command, **kwargs):
        calls.append(kwargs["timeout"])
        if len(calls) == 1:
            clock[0] += kwargs["timeout"]
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout=b"decoded audio", stderr=b"")

    monkeypatch.setattr(
        smoke,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)),
    )
    monkeypatch.setattr(smoke.subprocess, "run", run)
    assert smoke.capture_published_audio("rtsp://test/floor") == b"decoded audio"
    assert calls == [15, 14.5]


@pytest.mark.parametrize("failure", ["timeout", "timeout_with_stderr", "exit"])
def test_rtsp_capture_reports_latest_failure_at_deadline(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """Both timeout and exit diagnostics survive retries until the total deadline."""
    clock = [0.0]
    calls = []

    def run(command, **kwargs):
        calls.append(kwargs["timeout"])
        clock[0] += kwargs["timeout"]
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 1, stdout=b"", stderr=b"old failure")
        if failure.startswith("timeout"):
            stderr = b"latest timeout detail" if failure == "timeout_with_stderr" else None
            raise subprocess.TimeoutExpired(command, kwargs["timeout"], stderr=stderr)
        return subprocess.CompletedProcess(command, 1, stdout=b"", stderr=b"latest exit detail")

    monkeypatch.setattr(
        smoke,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)),
    )
    monkeypatch.setattr(smoke.subprocess, "run", run)
    with pytest.raises(AssertionError) as error:
        smoke.capture_published_audio("rtsp://test/floor")
    detail = str(error.value)
    assert "old failure" not in detail
    assert ("timed out" if failure.startswith("timeout") else "latest exit detail") in detail
    if failure == "timeout_with_stderr":
        assert "latest timeout detail" in detail
    assert calls == [15, 14.5]
    assert clock[0] == 30


def test_empty_room_tracker_leaves_after_grace_period() -> None:
    tracker = EmptyRoomTracker(grace_seconds=10)

    assert tracker.update(1, now=100.0) is False
    assert tracker.update(1, now=109.9) is False
    assert tracker.update(1, now=110.0) is True


def test_empty_room_tracker_resets_when_human_returns() -> None:
    tracker = EmptyRoomTracker(grace_seconds=10)

    assert tracker.update(1, now=100.0) is False
    assert tracker.update(2, now=105.0) is False
    assert tracker.update(1, now=106.0) is False
    assert tracker.update(1, now=115.9) is False
    assert tracker.update(1, now=116.0) is True


def test_empty_room_tracker_resets_when_count_is_unknown() -> None:
    tracker = EmptyRoomTracker(grace_seconds=10)

    assert tracker.update(1, now=100.0) is False
    assert tracker.update(None, now=105.0) is False
    assert tracker.update(1, now=106.0) is False
    assert tracker.update(1, now=116.0) is True


@pytest.mark.parametrize("participant_count", [0, 2, 3, None])
def test_empty_room_tracker_does_not_leave_without_confirmed_empty_room(
    participant_count: int | None,
) -> None:
    tracker = EmptyRoomTracker(grace_seconds=10)

    assert tracker.update(1, now=100.0) is False
    assert tracker.update(participant_count, now=105.0) is False


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "Infinity", "soon", ""])
def test_empty_room_grace_falls_back_for_unusable_values(raw: str) -> None:
    assert empty_room_grace_seconds(raw) == 90.0


def test_empty_room_grace_accepts_finite_values_and_clamps_negatives() -> None:
    assert empty_room_grace_seconds(None) == 90.0
    assert empty_room_grace_seconds("30") == 30.0
    assert empty_room_grace_seconds("0") == 0.0
    assert empty_room_grace_seconds("-5") == 0.0
