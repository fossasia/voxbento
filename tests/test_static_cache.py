"""JavaScript under /static must be revalidated, so a deploy cannot mix new and stale modules (#1486)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from portal.static_files import REVALIDATE, PortalStaticFiles

STATIC_DIR = Path(__file__).resolve().parent.parent / "portal" / "static"
RELATIVE_IMPORT = re.compile(r"""^\s*import\b[^'"]*\bfrom\s+['"]\./([^'"]+)['"]""", re.MULTILINE)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.mount("/static", PortalStaticFiles(directory=STATIC_DIR), name="static")
    return TestClient(app)


@pytest.mark.parametrize("module", ["booth-reconnect.js", "mic-activity.js", "interpreter-booth.js"])
def test_js_modules_are_revalidated(client, module):
    response = client.get(f"/static/js/{module}")
    assert response.status_code == 200
    assert response.headers["cache-control"] == REVALIDATE == "no-cache"
    # Revalidation stays cheap because the validators are still sent.
    assert response.headers["etag"]
    assert response.headers["last-modified"]


def test_versioned_entry_script_is_revalidated_too(client):
    assert client.get("/static/js/interpreter-booth.js?v=abc123").headers["cache-control"] == "no-cache"


def test_unchanged_module_revalidates_to_304_with_the_same_policy(client):
    etag = client.get("/static/js/booth-reconnect.js").headers["etag"]
    response = client.get("/static/js/booth-reconnect.js", headers={"If-None-Match": etag})
    assert response.status_code == 304
    assert response.headers["cache-control"] == "no-cache"


def test_other_assets_keep_their_caching(client):
    stylesheet = sorted((STATIC_DIR / "css").glob("*.css"))[0].name
    response = client.get(f"/static/css/{stylesheet}")
    assert response.status_code == 200
    assert "cache-control" not in response.headers


def test_every_shared_module_imported_by_another_script_is_covered(client):
    """Any module reached by a relative import, now or added later, gets the header."""
    imported = {
        module
        for script in (STATIC_DIR / "js").glob("*.js")
        for module in RELATIVE_IMPORT.findall(script.read_text(encoding="utf-8"))
    }
    assert imported, "expected the static scripts to import shared modules"
    for module in sorted(imported):
        assert client.get(f"/static/js/{module}").headers["cache-control"] == "no-cache", module


def test_portal_app_serves_static_with_revalidation():
    from fastapi_app import app

    mounts = [route for route in app.routes if getattr(route, "path", None) == "/static"]
    assert len(mounts) == 1
    assert isinstance(mounts[0].app, PortalStaticFiles)
