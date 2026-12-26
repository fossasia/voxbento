from __future__ import annotations

import logging
import re
import time
from urllib.parse import urlparse

import httpx
import jwt as pyjwt
from fastapi import HTTPException, Request, status
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import TypeAdapter, ValidationError
from starlette.requests import HTTPConnection

from portal.auth import decode_token, is_listener_token
from portal.config import settings
from portal.globals import booths, get_http_client
from portal.outage_log import OutageLog

logger = logging.getLogger(__name__)


def local_path(url: str) -> str:
    """Return *url* if it is a path on this site, else an empty string."""
    url = url.replace("\\", "").strip()
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    # A browser reads "//host" (and "///host") as another site even when urlparse finds no host in it.
    if not parsed.netloc and not parsed.scheme and url.startswith("/") and not url.startswith("//"):
        return url
    return ""


def safe_redirect(url: str, status_code: int = status.HTTP_303_SEE_OTHER) -> RedirectResponse:
    return RedirectResponse(url=local_path(url) or "/", status_code=status_code)


def _make_jitsi_url(base_url: str, room: str) -> str:
    """Return a full Jitsi meeting URL.

    If *room* is already an absolute URL it is returned unchanged, so
    existing deployments that stored a full URL in DEFAULT_JITSI_ROOM
    are not broken by the base-URL prefix.
    """
    if room.startswith(("http://", "https://")):
        return room
    return f"{base_url.rstrip('/')}/{room.lstrip('/')}"


def default_meeting_name(event_slug: str, room_id: int, display_name: str) -> str:
    """The Jitsi room a newly added VoxBento room gets.

    It ends with the room id, so no two rooms share one. Only the ASCII letters and digits of the room's name
    are kept, so by the name alone "主会场" and "会议室" were one meeting, and so were "Main Hall" and "Main-Hall"
    (#1485). A long name is cut to keep the whole within the 200 characters a meeting link may have.

    Two hyphens come before the id ("Voxbento-qa-MainHall--7", and "Voxbento-qa---7" when nothing of the name
    is left). Rooms added before #1485 keep "Voxbento-<event>-<name>", which never has two hyphens in a row: an
    event slug has none, and no hyphen is left in the name. So a new room's meeting is not one an older room
    keeps, in any event (the room "130" of "summit-hall" keeps "Voxbento-summit-hall-130").
    """
    clean_name = re.sub("[^a-zA-Z0-9]+", "", display_name)
    clean_name = clean_name[: 200 - len(f"Voxbento-{event_slug}---{room_id}")]
    return f"Voxbento-{event_slug}-{clean_name}--{room_id}"


# Cache for MediaMTX health check — avoids redundant HTTP calls on every page
# load. The health check is called from three endpoints (healthz, admin dashboard,
# interpreter status). A short TTL prevents stampeding the Control API while
# still keeping the status reasonably fresh.
_mediamtx_cache: tuple[float, bool] | None = None
_MEDIAMTX_CACHE_TTL = 5.0


async def _check_mediamtx() -> bool:
    """Non-blocking reachability check for MediaMTX API endpoint (cached)."""
    global _mediamtx_cache
    now = time.monotonic()
    if _mediamtx_cache is not None:
        expiry, ok = _mediamtx_cache
        if now < expiry:
            return ok
    base = settings.mediamtx_api_base
    if not base:
        _mediamtx_cache = (now + _MEDIAMTX_CACHE_TTL, False)
        return False
    try:
        client = get_http_client()
        r = await client.get(f"{base}/v3/paths/list", timeout=2.0)
        ok = r.status_code < 500
        _mediamtx_cache = (now + _MEDIAMTX_CACHE_TTL, ok)
        return ok
    except (httpx.ConnectError, httpx.TimeoutException, httpx.RequestError, RuntimeError):
        _mediamtx_cache = (now + _MEDIAMTX_CACHE_TTL, False)
        return False


# MediaMTX keeps paths added through the Control API in memory only, so a
# MediaMTX restart drops them while this cache still lists them (#729). Each
# entry records when its path was last confirmed, and a cache hit older than
# _PATH_RECHECK_SECS asks MediaMTX again before it is trusted.
_created_paths: dict[str, float] = {}
_PATH_RECHECK_SECS = 30.0

# Keyed by path so one path's success never closes another path's outage.
_path_outages: dict[str, OutageLog] = {}


def _path_failed(channel_id: str) -> None:
    if channel_id not in _path_outages:
        _path_outages[channel_id] = OutageLog(logger, f"mediamtx_path_ensure_failed path={channel_id}")
    _path_outages[channel_id].failed()


def _path_confirmed(channel_id: str, now: float) -> None:
    _created_paths[channel_id] = now
    outage = _path_outages.pop(channel_id, None)
    if outage is not None:
        outage.recovered()


async def _ensure_mediamtx_path(channel_id: str) -> None:
    """Create a named MediaMTX path with alwaysAvailable if it doesn't exist.

    alwaysAvailable keeps the stream alive during publisher handoffs so WHEP
    readers don't get disconnected.  This cannot be set on the wildcard
    all_others path, so we create named paths via the Control API.

    Uses ADD first; if the path already exists, PATCHes it to ensure
    alwaysAvailable is set. A cached path is re-checked after
    _PATH_RECHECK_SECS and re-added if a MediaMTX restart dropped it.
    Control API failures are non-fatal (the path falls back to all_others
    defaults) and are logged once per outage.
    """
    api_base = settings.mediamtx_api_base
    if not api_base:
        return
    now = time.monotonic()
    confirmed_at = _created_paths.get(channel_id)
    if confirmed_at is not None and now - confirmed_at < _PATH_RECHECK_SECS:
        return
    body = {
        "alwaysAvailable": True,
        "alwaysAvailableTracks": [{"codec": "Opus"}],
        "overridePublisher": True,
    }
    # Floor publishers are selected explicitly, never by a last-publisher-wins race.
    if channel_id.endswith("/floor"):
        body = {"alwaysAvailable": False, "overridePublisher": False}
    try:
        client = get_http_client()
        if confirmed_at is not None:
            r = await client.get(f"{api_base}/v3/config/paths/get/{channel_id}", timeout=3.0)
            if r.status_code == 200:
                _path_confirmed(channel_id, now)
                return
            if r.status_code != 404:
                _path_failed(channel_id)
                return
            logger.warning("mediamtx_path_missing path=%s recreating", channel_id)
        r = await client.post(
            f"{api_base}/v3/config/paths/add/{channel_id}",
            json=body,
            timeout=3.0,
        )
        if r.status_code == 400 and "already exists" in r.text.lower():
            # Path exists but may lack alwaysAvailable — patch it
            r = await client.patch(
                f"{api_base}/v3/config/paths/patch/{channel_id}",
                json=body,
                timeout=3.0,
            )
        if r.status_code == 200:
            _path_confirmed(channel_id, now)
        else:
            _path_failed(channel_id)
    except (httpx.ConnectError, httpx.TimeoutException, httpx.RequestError, RuntimeError):
        _path_failed(channel_id)  # Non-fatal; path will use all_others defaults


def _require_access(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    token_query: str | None = None,
    session_payload: dict | None = None,
) -> None:
    """Allow request with a valid credential, or anonymously in debug mode."""
    if not settings.booth_access_token:
        if not settings.debug:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="BOOTH_ACCESS_TOKEN is not configured on this server.",
            )
        return
    if credentials is not None:
        if credentials.credentials == settings.booth_access_token:
            return
        try:
            payload = decode_token(credentials.credentials)
            if is_listener_token(payload):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="Listener tokens cannot be used for this API."
                )
            return
        except pyjwt.InvalidTokenError:
            pass
    if token_query and token_query == settings.booth_access_token:
        return

    # Cookie Fallback
    from portal.auth import get_booth_session

    payload = session_payload if session_payload is not None else get_booth_session(request)
    if payload:
        if is_listener_token(payload):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Listener tokens cannot be used for this API."
            )
        return

    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid or missing auth token.")


async def _resolve_whip_url(booth_id: str, participant_id: str, language: str, channel_id: str) -> dict:
    """Check publish permission and return the WHIP URL payload.

    Used by the event-scoped ``/api/events/{slug}/booths/{lang}/whip-url`` endpoint.
    Raises :class:`HTTPException` on permission/lookup failures.
    """
    try:
        await booths.check_publish_permission(booth_id, participant_id, language, channel_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    await _ensure_mediamtx_path(channel_id)
    whip_url = f"{settings.mediamtx_whip_base}/{channel_id}/whip"
    return {"whip_url": whip_url, "channel_id": channel_id, "booth_id": booth_id}


def verify_same_origin(request: Request) -> bool:
    """Validate that the request Origin or Referer matches the request Host header.

    Protects state-changing POST endpoints against CSRF.
    """
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    host = request.headers.get("host")

    target_url = origin or referer
    if not target_url:
        return False

    parsed = urlparse(target_url)
    if not parsed.netloc:
        return False

    return parsed.netloc.lower() == (host or "").lower()


def get_client_ip(request: Request) -> str:
    """Extract client IP address from the ASGI connection.

    Only the ASGI server's resolved peer (request.client.host) is trusted.
    Forwarded headers must be processed by a configured trusted proxy chain
    (e.g. Uvicorn's ProxyHeadersMiddleware via FORWARDED_ALLOW_IPS), never
    parsed directly from raw request headers.
    """
    return request.client.host if request.client else "unknown"


# The IDs an INTEGER primary key holds in PostgreSQL (signed 32-bit). SQLite holds more,
# but an ID that only fits there is never the ID of a row.
MIN_DB_ID = -(2**31)
MAX_DB_ID = 2**31 - 1
_INT_PATH_PARAM = TypeAdapter(int)


def is_out_of_range_id(value: str | int) -> bool:
    """Tell whether a number is one no INTEGER primary key can hold.

    A string is read the way an ``int`` path parameter reads it, so a value that is not a
    number at all is left for the normal validation error.
    """
    try:
        number = _INT_PATH_PARAM.validate_python(value)
    except ValidationError as error:
        # More digits than an int may have is out of range; anything else is not a number.
        return any(detail["type"] == "int_parsing_size" for detail in error.errors())
    return not MIN_DB_ID <= number <= MAX_DB_ID


async def reject_out_of_range_ids(connection: HTTPConnection) -> None:
    """Answer 404 for an integer ID in the URL path that no row can have.

    Path parameters typed ``int`` accept any number of digits, and a query with a number
    outside the range of the column raises instead of finding nothing. Text IDs are left alone.
    """
    if connection.scope["type"] != "http":
        return
    dependant = getattr(connection.scope.get("route"), "dependant", None)
    if dependant is None:
        return
    for param in dependant.path_params:
        value = connection.path_params.get(param.name)
        if param.field_info.annotation is int and isinstance(value, str) and is_out_of_range_id(value):
            raise HTTPException(status_code=404, detail="Not found.")
