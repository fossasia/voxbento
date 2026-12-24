from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest

import portal.utils as utils_mod

pytestmark = pytest.mark.anyio

API_BASE = "http://mediamtx:9997"
CHANNEL = "demo/14/en"
FAILED = f"mediamtx_path_ensure_failed path={CHANNEL}"


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self) -> dict:
        return self._payload


class _FakeMediaMTX:
    """Control API that, like MediaMTX, keeps API-added paths in memory only."""

    def __init__(self) -> None:
        self.paths: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.down = False
        self.get_status: int | None = None

    def restart(self) -> None:
        self.paths.clear()

    def _name(self, url: str, action: str) -> str:
        return url.split(f"{API_BASE}/v3/config/paths/{action}/", 1)[1]

    def _record(self, method: str, url: str) -> None:
        self.calls.append((method, url))
        if self.down:
            raise httpx.ConnectError("control api down")

    async def get(self, url, timeout=None):
        self._record("GET", url)
        if self.get_status is not None:
            return _FakeResponse(self.get_status)
        conf = self.paths.get(self._name(url, "get"))
        return _FakeResponse(200, conf) if conf is not None else _FakeResponse(404)

    async def post(self, url, json=None, timeout=None):
        self._record("POST", url)
        name = self._name(url, "add")
        if name in self.paths:
            return _FakeResponse(400, text="path already exists")
        self.paths[name] = dict(json)
        return _FakeResponse(200)

    async def patch(self, url, json=None, timeout=None):
        self._record("PATCH", url)
        name = self._name(url, "patch")
        if name not in self.paths:
            return _FakeResponse(404)
        self.paths[name].update(json)
        return _FakeResponse(200)


_clock = SimpleNamespace(now=1000.0)


@pytest.fixture
def mtx(monkeypatch):
    fake = _FakeMediaMTX()
    _clock.now = 1000.0
    monkeypatch.setattr(utils_mod.settings, "mediamtx_api_base", API_BASE)
    monkeypatch.setattr(utils_mod, "get_http_client", lambda: fake)
    monkeypatch.setattr(utils_mod, "time", SimpleNamespace(monotonic=lambda: _clock.now))
    utils_mod._created_paths.clear()
    monkeypatch.setattr(utils_mod, "_path_outages", {}, raising=False)
    yield fake
    utils_mod._created_paths.clear()


def _expire() -> None:
    _clock.now += 31.0


async def test_cache_hit_within_window_skips_control_api(mtx):
    await utils_mod._ensure_mediamtx_path(CHANNEL)
    assert mtx.paths[CHANNEL]["alwaysAvailable"] is True
    mtx.calls.clear()

    await utils_mod._ensure_mediamtx_path(CHANNEL)

    assert mtx.calls == []


async def test_mediamtx_restart_recreates_cached_path(mtx):
    await utils_mod._ensure_mediamtx_path(CHANNEL)
    mtx.restart()
    _expire()
    mtx.calls.clear()

    await utils_mod._ensure_mediamtx_path(CHANNEL)

    assert [m for m, _ in mtx.calls] == ["GET", "POST"]
    assert mtx.paths[CHANNEL] == {
        "alwaysAvailable": True,
        "alwaysAvailableTracks": [{"codec": "Opus"}],
        "overridePublisher": True,
    }
    mtx.calls.clear()
    await utils_mod._ensure_mediamtx_path(CHANNEL)
    assert mtx.calls == []


async def test_recheck_of_surviving_path_only_reads(mtx):
    await utils_mod._ensure_mediamtx_path(CHANNEL)
    _expire()
    mtx.calls.clear()

    await utils_mod._ensure_mediamtx_path(CHANNEL)
    await utils_mod._ensure_mediamtx_path(CHANNEL)

    assert mtx.calls == [("GET", f"{API_BASE}/v3/config/paths/get/{CHANNEL}")]


async def test_uncached_existing_path_is_patched(mtx):
    mtx.paths[CHANNEL] = {"alwaysAvailable": False}

    await utils_mod._ensure_mediamtx_path(CHANNEL)

    assert [m for m, _ in mtx.calls] == ["POST", "PATCH"]
    assert mtx.paths[CHANNEL]["alwaysAvailable"] is True
    assert CHANNEL in utils_mod._created_paths


async def test_restart_recreates_floor_path_without_override(mtx):
    floor = "demo/14/floor"
    await utils_mod._ensure_mediamtx_path(floor)
    mtx.restart()
    _expire()

    await utils_mod._ensure_mediamtx_path(floor)

    assert mtx.paths[floor] == {"alwaysAvailable": False, "overridePublisher": False}


async def test_control_api_outage_is_non_fatal_logged_once_and_recovers(mtx, caplog):
    caplog.set_level(logging.WARNING, logger="portal.utils")
    await utils_mod._ensure_mediamtx_path(CHANNEL)
    mtx.restart()
    mtx.down = True
    _expire()

    await utils_mod._ensure_mediamtx_path(CHANNEL)
    await utils_mod._ensure_mediamtx_path(CHANNEL)

    failures = [r for r in caplog.records if r.getMessage() == FAILED]
    assert len(failures) == 1
    assert CHANNEL in utils_mod._created_paths

    mtx.down = False
    await utils_mod._ensure_mediamtx_path(CHANNEL)

    assert mtx.paths[CHANNEL]["alwaysAvailable"] is True
    assert any(r.getMessage().startswith(f"{FAILED} recovered") for r in caplog.records)


async def test_unexpected_recheck_status_keeps_entry_for_retry(mtx, caplog):
    caplog.set_level(logging.WARNING, logger="portal.utils")
    await utils_mod._ensure_mediamtx_path(CHANNEL)
    _expire()
    mtx.get_status = 500
    mtx.calls.clear()

    await utils_mod._ensure_mediamtx_path(CHANNEL)
    await utils_mod._ensure_mediamtx_path(CHANNEL)

    assert [m for m, _ in mtx.calls] == ["GET", "GET"]
    assert any(r.getMessage() == FAILED for r in caplog.records)


async def test_rejected_add_is_logged_and_not_cached(mtx, caplog, monkeypatch):
    caplog.set_level(logging.WARNING, logger="portal.utils")

    async def reject(url, json=None, timeout=None):
        return _FakeResponse(400, text="invalid path name")

    monkeypatch.setattr(mtx, "post", reject)

    await utils_mod._ensure_mediamtx_path(CHANNEL)

    assert CHANNEL not in utils_mod._created_paths
    assert any(r.getMessage() == FAILED for r in caplog.records)


async def test_without_api_base_is_a_no_op(mtx, monkeypatch):
    monkeypatch.setattr(utils_mod.settings, "mediamtx_api_base", "")

    await utils_mod._ensure_mediamtx_path(CHANNEL)

    assert mtx.calls == []
    assert not utils_mod._created_paths


async def test_other_path_success_does_not_end_a_path_outage(mtx, caplog, monkeypatch):
    caplog.set_level(logging.WARNING, logger="portal.utils")
    real_post = mtx.post

    async def reject_channel(url, json=None, timeout=None):
        if url.endswith(CHANNEL):
            return _FakeResponse(400, text="invalid path name")
        return await real_post(url, json=json, timeout=timeout)

    monkeypatch.setattr(mtx, "post", reject_channel)

    await utils_mod._ensure_mediamtx_path(CHANNEL)
    await utils_mod._ensure_mediamtx_path("demo/14/de")
    await utils_mod._ensure_mediamtx_path(CHANNEL)

    messages = [r.getMessage() for r in caplog.records]
    assert messages.count(FAILED) == 1
    assert not any("recovered" in m for m in messages)
