"""Static file serving that keeps a page's JavaScript modules in step after a deploy."""

from __future__ import annotations

import hashlib
import os

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse
from starlette.types import Scope

#: Cache, but ask the server before each reuse: an unchanged file costs a 304, not a download.
REVALIDATE = "no-cache"
_MODULE_SUFFIXES = (".js", ".mjs")


def _is_module(path: str | os.PathLike[str]) -> bool:
    return os.fspath(path).endswith(_MODULE_SUFFIXES)


def content_etag(path: str | os.PathLike[str]) -> str:
    """An ETag from the file's bytes, so changed content always gets a new validator."""
    with open(path, "rb") as file:
        return f'"{hashlib.sha256(file.read()).hexdigest()[:32]}"'


class PortalStaticFiles(StaticFiles):
    """Serve ``/static``, making browsers revalidate JavaScript before reusing a cached copy.

    Pages load their entry script as ``?v=<asset version>``, which changes on every deploy, but
    the modules it imports (``./booth-reconnect.js``) carry no version. With no Cache-Control,
    a browser or CDN may reuse those for hours, pairing a new entry script with an old module.
    If the new script imports an export the old module lacks, the module graph fails and none
    of the page's script runs. ``no-cache`` closes that window for responses served with it.
    Other assets keep their caching.

    JavaScript gets a content-derived ETag instead of StaticFiles' size-and-mtime one, so a
    changed module is never answered with 304 because its metadata happens to match.
    """

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        if not _is_module(full_path):
            return super().file_response(full_path, stat_result, scope, status_code)
        response = FileResponse(full_path, status_code=status_code, stat_result=stat_result)
        response.headers["etag"] = content_etag(full_path)
        response.headers["cache-control"] = REVALIDATE
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            # Keeps Cache-Control, so the browser keeps revalidating instead of caching heuristically.
            return NotModifiedResponse(response.headers)
        return response

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code == 404 and _is_module(path):
                # A cache must not keep serving "not found" once the module is deployed.
                raise HTTPException(status_code=404, headers={"Cache-Control": REVALIDATE}) from exc
            raise
