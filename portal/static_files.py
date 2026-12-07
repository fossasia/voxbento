"""Static file serving that keeps a page's JavaScript modules in step after a deploy."""

from __future__ import annotations

import os

from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

#: Cache, but ask the server before each reuse: an unchanged file costs a 304, not a download.
REVALIDATE = "no-cache"
_MODULE_SUFFIXES = (".js", ".mjs")


class PortalStaticFiles(StaticFiles):
    """Serve ``/static``, making browsers revalidate JavaScript before reusing a cached copy.

    Pages load their entry script as ``?v=<asset version>``, which changes on every deploy, but
    the modules it imports (``./booth-reconnect.js``) carry no version. With no Cache-Control,
    a browser or CDN may reuse those for hours, pairing a new entry script with an old module.
    If the new script imports an export the old module lacks, the module graph fails and none
    of the page's script runs. ``no-cache`` closes that window. The ETag and Last-Modified
    headers StaticFiles already sends keep revalidation cheap. Other assets keep their caching.
    """

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        if os.fspath(full_path).endswith(_MODULE_SUFFIXES):
            # Also on a 304, so the browser keeps revalidating instead of caching heuristically.
            response.headers["Cache-Control"] = REVALIDATE
        return response
