from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import Mock

os.environ["BOOTH_ACCESS_TOKEN"] = ""

import pytest
from fastapi.testclient import TestClient

import portal.globals as portal_globals
from fastapi_app import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db():
    import anyio

    from portal.database import configure, dispose, init_db

    configure("sqlite+aiosqlite://")
    anyio.run(init_db)
    yield
    anyio.run(dispose)


def test_voxbento_local_page_renders_successfully():
    response = client.get("/local")
    assert response.status_code == 200
    html = response.text
    assert "VoxBento Local" in html
    assert "Desktop Console" in html
    assert "Apple macOS" in html
    assert "Microsoft Windows" in html
    assert "Linux / Ubuntu" in html
    assert "github.com/ArnavBallinCode/voxa" in html


def test_voxbento_local_page_trailing_slash_renders_successfully():
    response = client.get("/local/")
    assert response.status_code == 200
    assert "VoxBento Local" in response.text


def test_home_page_contains_local_download_links():
    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    assert "/local" in html
    assert "Local App" in html
    assert "Download App" in html


@pytest.mark.parametrize("path", ["/", "/local", "/login"])
def test_copyright_year_updates_without_restarting(path, monkeypatch):
    clock = Mock()
    monkeypatch.setattr(portal_globals, "datetime", clock, raising=False)
    for year in (2026, 2027, 2028):
        clock.now.return_value = datetime(year, 1, 1, tzinfo=UTC)
        response = client.get(path)
        assert response.status_code == 200
        assert f"&copy; {year} VoxBento." in response.text
