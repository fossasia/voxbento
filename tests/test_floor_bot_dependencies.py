from __future__ import annotations

import io
import json
import math
import re
import shlex
import struct
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import check_floor_bot_image_size as image_size
import floor_bot_container_smoke as smoke
import pytest
from floor_bot_container_smoke import assert_fixture_tone

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "floor-bot"))

from bot import EmptyRoomTracker, empty_room_grace_seconds  # noqa: E402


def _iter_executable_commands(dockerfile: str) -> list[list[str]]:
    """Extract executable command argvs from RUN, CMD, and ENTRYPOINT instructions."""
    logical_lines = dockerfile.replace("\\\n", " ").splitlines()
    instructions = [
        line.strip().split(maxsplit=1) for line in logical_lines if line.strip() and not line.lstrip().startswith("#")
    ]
    commands: list[list[str]] = []
    for instruction, command in instructions:
        if instruction.upper() not in {"RUN", "CMD", "ENTRYPOINT"} or len(command) == 0:
            continue
        if command.startswith("["):
            argv = json.loads(command)
            command = argv[2] if argv[:2] in (["sh", "-c"], ["bash", "-c"]) else shlex.join(argv)
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        current: list[str] = []
        for token in lexer:
            if token in {";", "&&", "||", "|"}:
                if current:
                    commands.append(current)
                    current = []
            else:
                current.append(token)
        if current:
            commands.append(current)
    return commands


def _extract_requirements_playwright_pins(requirements: str) -> list[str]:
    """Return Playwright pins from a requirements.txt file."""
    pins: list[str] = []
    for raw_line in requirements.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if re.match(r"playwright(?:$|[=<>~!\[])", line, re.IGNORECASE):
            pin = re.fullmatch(r"playwright==([\d.]+)", line, re.IGNORECASE)
            assert pin, f"Playwright requirement must use an exact SDK pin: {line}"
            pins.append(pin[1])
    return pins


def assert_playwright_sdk_installs_chromium(dockerfile: str, requirements: str | None = None) -> None:
    """Require a pinned SDK to install only the browser it will launch."""
    logical_lines = dockerfile.replace("\\\n", " ").splitlines()
    instructions = [
        line.strip().split(maxsplit=1) for line in logical_lines if line.strip() and not line.lstrip().startswith("#")
    ]
    images = [rest for keyword, rest in instructions if keyword.upper() == "FROM"]
    assert images == ["python:3.12-slim-bookworm"], "Use the slim Python base instead of the all-browser image"

    sdk_pins: list[str] = []
    chromium_installs = 0

    for argv in _iter_executable_commands(dockerfile):
        normalized = argv[2:] if argv[:1] in (["python"], ["python3"]) and argv[1:3] == ["-m", "pip"] else argv
        if normalized[:2] in (["pip", "install"], ["pip3", "install"]):
            args = normalized[2:]
            idx = 0
            while idx < len(args):
                arg = args[idx]
                if arg in {"-r", "--requirement"}:
                    assert idx + 1 < len(args), "Missing requirements file path after -r"
                    assert requirements is not None, "Requirements content must be provided when using -r"
                    sdk_pins.extend(_extract_requirements_playwright_pins(requirements))
                    idx += 2
                    continue
                if arg.startswith("-"):
                    idx += 1
                    continue
                if re.match(r"playwright(?:$|[=<>~!\[])", arg, re.IGNORECASE):
                    pin = re.fullmatch(r"playwright==([\d.]+)", arg, re.IGNORECASE)
                    assert pin, f"Playwright install must use an exact SDK pin: {arg}"
                    sdk_pins.append(pin[1])
                idx += 1
            continue

        pw_args = (
            argv[3:]
            if argv[:1] in (["python"], ["python3"]) and argv[1:3] == ["-m", "playwright"]
            else (argv[1:] if argv[:1] == ["playwright"] else None)
        )
        if pw_args and pw_args[:1] == ["install"]:
            install_args = pw_args[1:]
            assert "--with-deps" in install_args, "Playwright install must include --with-deps"
            browsers = [arg for arg in install_args if not arg.startswith("-")]
            assert browsers == ["chromium"], (
                f"Install only Chromium using the pinned Playwright SDK; got {browsers}"
            )
            chromium_installs += 1

    assert len(sdk_pins) == 1, f"Expected one exact Playwright Python SDK pin, got {sdk_pins}"
    assert chromium_installs == 1, "Expected one Chromium-only playwright install command"


def test_floor_bot_installs_pinned_playwright_and_chromium() -> None:
    """The SDK itself installs Chromium, so browser and SDK versions cannot drift."""
    root = Path(__file__).resolve().parents[1] / "floor-bot"
    dockerfile = (root / "Dockerfile").read_text()
    requirements = (root / "requirements.txt").read_text()
    assert_playwright_sdk_installs_chromium(dockerfile, requirements=requirements)


@pytest.mark.parametrize(
    ("install", "requirements"),
    [
        ("RUN pip install playwright && playwright install --with-deps chromium", None),
        ("RUN pip install playwright>=1.66.0 && playwright install --with-deps chromium", None),
        ("RUN pip install playwright==1.66.0", None),
        ("RUN pip install playwright==1.66.0 && playwright install --with-deps", None),
        ("RUN pip install playwright==1.66.0 && playwright install chromium", None),
        ("RUN pip install playwright==1.66.0 && playwright install --with-deps chromium firefox", None),
        ('RUN echo "pip install playwright==1.66.0 && playwright install --with-deps chromium"', None),
        ("# RUN pip install playwright==1.66.0 && playwright install --with-deps chromium", None),
        ("RUN pip install -r requirements.txt && playwright install --with-deps chromium", "playwright>=1.66.0\n"),
    ],
)
def test_floor_bot_rejects_unpinned_or_unbounded_browser_installs(install: str, requirements: str | None) -> None:
    """Reject unpinned SDKs, inert text/comments, and installs that do not select only Chromium."""
    dockerfile = "FROM python:3.12-slim-bookworm\n" + install
    with pytest.raises(AssertionError):
        assert_playwright_sdk_installs_chromium(dockerfile, requirements=requirements)


def test_compressed_layers_size_compresses_each_layer_independently() -> None:
    """Duplicate layer payloads must not benefit from cross-layer compression."""
    payload = (b"voxbento-floor-bot-layer-data-" + bytes(range(256))) * 200
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for layer_name in ("layer1/layer.tar", "layer2/layer.tar"):
            info = tarfile.TarInfo(layer_name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        manifest = json.dumps([{"Layers": ["layer1/layer.tar", "layer2/layer.tar"]}]).encode()
        m_info = tarfile.TarInfo("manifest.json")
        m_info.size = len(manifest)
        tf.addfile(m_info, io.BytesIO(manifest))

    buf.seek(0)
    two_layers = image_size.compressed_layers_size(buf)

    single_buf = io.BytesIO()
    with tarfile.open(fileobj=single_buf, mode="w") as tf:
        info = tarfile.TarInfo("layer1/layer.tar")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
        manifest = json.dumps([{"Layers": ["layer1/layer.tar"]}]).encode()
        m_info = tarfile.TarInfo("manifest.json")
        m_info.size = len(manifest)
        tf.addfile(m_info, io.BytesIO(manifest))

    single_buf.seek(0)
    one_layer = image_size.compressed_layers_size(single_buf)
    assert two_layers == 2 * one_layer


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
