"""JavaScript under /static must be revalidated, so a deploy cannot mix new and stale modules (#1486)."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fastapi_app import app as portal_app
from portal.static_files import REVALIDATE, PortalStaticFiles, content_etag

STATIC_DIR = Path(__file__).resolve().parent.parent / "portal" / "static"
RELATIVE_IMPORT = re.compile(r"""^\s*import\b[^'"]*\bfrom\s+['"]\./([^'"]+)['"]""", re.MULTILINE)


def _client(directory: Path) -> TestClient:
    app = FastAPI()
    app.mount("/static", PortalStaticFiles(directory=directory), name="static")
    return TestClient(app)


@pytest.fixture
def client() -> TestClient:
    return _client(STATIC_DIR)


@pytest.mark.parametrize("module", ["booth-reconnect.js", "mic-activity.js", "interpreter-booth.js"])
def test_js_modules_are_revalidated(client, module):
    response = client.get(f"/static/js/{module}")
    assert response.status_code == 200
    assert response.headers["cache-control"] == REVALIDATE == "no-cache"
    # Revalidation stays cheap because the validators are still sent.
    assert response.headers["etag"] == content_etag(STATIC_DIR / "js" / module)
    assert response.headers["last-modified"]


def test_versioned_entry_script_is_revalidated_too(client):
    response = client.get("/static/js/interpreter-booth.js?v=abc123")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"


def test_unchanged_module_revalidates_to_304_with_the_same_policy(client):
    etag = client.get("/static/js/booth-reconnect.js").headers["etag"]
    response = client.get("/static/js/booth-reconnect.js", headers={"If-None-Match": etag})
    assert response.status_code == 304
    assert response.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("if_none_match", ['"x,*,y"', '"x", "*"'])
def test_quoted_star_or_comma_is_not_a_wildcard(client, if_none_match):
    response = client.get("/static/js/booth-reconnect.js", headers={"If-None-Match": if_none_match})
    assert response.status_code == 200


def test_bare_star_and_weak_tag_in_a_list_still_match(client):
    etag = client.get("/static/js/booth-reconnect.js").headers["etag"]
    for header in ("*", f'"other", W/{etag}'):
        response = client.get("/static/js/booth-reconnect.js", headers={"If-None-Match": header})
        assert response.status_code == 304


def test_changed_module_with_identical_size_and_mtime_is_not_a_304(tmp_path):
    """A deploy that keeps a module's size and timestamp must still serve its new content."""
    module = tmp_path / "js" / "dep.js"
    module.parent.mkdir()
    module.write_bytes(b"export const a = 1\n")
    client = _client(tmp_path)
    old_etag = client.get("/static/js/dep.js").headers["etag"]

    stat = module.stat()
    module.write_bytes(b"export const b = 2\n")  # same length
    os.utime(module, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    response = client.get("/static/js/dep.js", headers={"If-None-Match": old_etag})
    assert response.status_code == 200
    assert response.content == b"export const b = 2\n"


def test_changed_module_is_not_a_304_by_date_alone(tmp_path):
    """Only the content ETag decides a module's 304; an unchanged date must not keep old bytes."""
    module = tmp_path / "js" / "dep.js"
    module.parent.mkdir()
    module.write_bytes(b"export const a = 1\n")
    client = _client(tmp_path)
    last_modified = client.get("/static/js/dep.js").headers["last-modified"]

    stat = module.stat()
    module.write_bytes(b"export const b = 2\n")
    os.utime(module, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    response = client.get("/static/js/dep.js", headers={"If-Modified-Since": last_modified})
    assert response.status_code == 200
    assert response.content == b"export const b = 2\n"


def test_missing_module_404_is_not_cached(client):
    response = client.get("/static/js/not-deployed-yet.js")
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-cache"


def test_other_assets_keep_their_caching(client, tmp_path):
    stylesheet = sorted((STATIC_DIR / "css").glob("*.css"))[0]
    response = client.get(f"/static/css/{stylesheet.name}")
    assert response.status_code == 200
    assert "cache-control" not in response.headers
    assert client.get("/static/css/missing.css").headers.get("cache-control") is None
    # Non-JavaScript files keep StaticFiles' own metadata-derived ETag.
    shutil.copy(stylesheet, tmp_path / stylesheet.name)
    assert _client(tmp_path).get(f"/static/{stylesheet.name}").headers["etag"] != content_etag(stylesheet)


def test_every_shared_module_imported_by_another_script_is_covered(client):
    """Any module reached by a relative import, now or added later, gets the header."""
    imported = {
        module
        for script in (STATIC_DIR / "js").glob("*.js")
        for module in RELATIVE_IMPORT.findall(script.read_text(encoding="utf-8"))
    }
    assert imported, "expected the static scripts to import shared modules"
    for module in sorted(imported):
        response = client.get(f"/static/js/{module}")
        assert response.status_code == 200, module
        assert response.headers["cache-control"] == "no-cache", module


def test_portal_app_serves_static_with_revalidation():
    mounts = [route for route in portal_app.routes if getattr(route, "path", None) == "/static"]
    assert len(mounts) == 1
    assert isinstance(mounts[0].app, PortalStaticFiles)


def test_portal_app_keeps_cache_control_on_a_missing_module():
    """The portal's own 404 handler must pass the header through for script requests."""
    response = TestClient(portal_app).get("/static/js/not-deployed-yet.js", headers={"Accept": "*/*"})
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-cache"


def test_portal_app_keeps_cache_control_on_a_missing_module_html_404():
    """A browser-style request gets the HTML 404 page, which must keep the header too."""
    response = TestClient(portal_app).get("/static/js/not-deployed-yet.js", headers={"Accept": "text/html"})
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-cache"
