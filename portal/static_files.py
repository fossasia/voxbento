"""Static file serving that keeps a page's JavaScript modules in step after a deploy."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import stat
from email.utils import formatdate

import anyio
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import Scope

#: Cache, but ask the server before each reuse: an unchanged file costs a 304, not a download.
REVALIDATE = "no-cache"
_MODULE_SUFFIXES = (".js", ".mjs")


def _is_module(path: str | os.PathLike[str]) -> bool:
    return os.fspath(path).endswith(_MODULE_SUFFIXES)


def _etag(data: bytes) -> str:
    return f'"{hashlib.sha256(data).hexdigest()[:32]}"'


def content_etag(path: str | os.PathLike[str]) -> str:
    """An ETag from the file's bytes, so changed content always gets a new validator."""
    with open(path, "rb") as file:
        return _etag(file.read())


def _read_snapshot(path: str | os.PathLike[str]) -> tuple[bytes, float]:
    """Read a file and its mtime from one open handle, so validators and body match."""
    with open(path, "rb") as file:
        return file.read(), os.fstat(file.fileno()).st_mtime


_ETAG_TOKEN = re.compile(r'(?:W/)?"[^"]*"')


def _etag_matches(etag: str, if_none_match: str | None) -> bool:
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    # Match whole quoted tags so a comma or "*" inside one is not read as a separator or wildcard.
    return etag in (tag.removeprefix("W/") for tag in _ETAG_TOKEN.findall(if_none_match))


class PortalStaticFiles(StaticFiles):
    """Serve ``/static``, making browsers revalidate JavaScript before reusing a cached copy.

    Pages load their entry script as ``?v=<asset version>``, which changes on every deploy, but
    the modules it imports (``./booth-reconnect.js``) carry no version. With no Cache-Control,
    a browser or CDN may reuse those for hours, pairing a new entry script with an old module.
    If the new script imports an export the old module lacks, the module graph fails and none
    of the page's script runs. ``no-cache`` closes that window for responses served with it.
    Other assets keep their caching.

    JavaScript is read once, off the event loop, and its ETag, 304 decision and body all come
    from those bytes. The ETag is content-derived and is the only validator used for a 304, so
    a changed module is never answered 304 because its size, mtime or date happens to match.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        if _is_module(path) and scope["method"] in ("GET", "HEAD"):
            response = await self._module_response(path, scope)
            if response is not None:
                return response
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code == 404 and _is_module(path):
                # A cache must not keep serving "not found" once the module is deployed.
                raise HTTPException(status_code=404, headers={"Cache-Control": REVALIDATE}) from exc
            raise

    async def _module_response(self, path: str, scope: Scope) -> Response | None:
        """Serve a JavaScript file, or return None to let StaticFiles handle the request."""
        try:
            full_path, stat_result = await anyio.to_thread.run_sync(self.lookup_path, path)
        except (OSError, ValueError):
            return None  # StaticFiles turns these into the right error response.
        if not (stat_result and stat.S_ISREG(stat_result.st_mode)):
            return None
        try:
            data, mtime = await anyio.to_thread.run_sync(_read_snapshot, full_path)
        except FileNotFoundError:
            return None  # Removed since the lookup: StaticFiles answers 404.
        headers = {
            "etag": _etag(data),
            "last-modified": formatdate(mtime, usegmt=True),
            "cache-control": REVALIDATE,
        }
        if _etag_matches(headers["etag"], Headers(scope=scope).get("if-none-match")):
            return Response(status_code=304, headers=headers)
        media_type = mimetypes.guess_type(full_path)[0] or "text/javascript"
        if scope["method"] == "HEAD":
            return Response(headers={**headers, "content-length": str(len(data))}, media_type=media_type)
        return Response(data, headers=headers, media_type=media_type)
