"""Unit tests for portal.utils helper functions."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from portal.utils import get_client_ip, verify_same_origin


@pytest.mark.parametrize(
    "scheme,origin,expected",
    [
        ("https", "http://test", False),
        ("http", "https://test", False),
        ("https", "https://test", True),
        ("http", "http://test", True),
    ],
)
def test_same_origin_requires_matching_scheme(scheme, origin, expected):
    request = Request(
        {
            "type": "http",
            "scheme": scheme,
            "path": "/",
            "headers": [(b"host", b"test"), (b"origin", origin.encode()), (b"x-forwarded-proto", b"https")],
        }
    )
    assert verify_same_origin(request) is expected


def _make_request(client_host: str | None = "192.0.2.1", headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    """Build a mock Starlette Request with an optional client host and header list."""
    client = (client_host, 12345) if client_host is not None else None
    scope = {
        "type": "http",
        "client": client,
        "headers": headers or [],
    }
    return Request(scope)


def test_get_client_ip_returns_resolved_client_host():
    """Verify that get_client_ip returns request.client.host for standard requests."""
    req = _make_request(client_host="203.0.113.195")
    assert get_client_ip(req) == "203.0.113.195"


def test_get_client_ip_ignores_unauthenticated_forwarded_headers():
    """Verify that get_client_ip ignores untrusted X-Forwarded-For and CF-Connecting-IP headers."""
    req = _make_request(
        client_host="203.0.113.195",
        headers=[
            (b"x-forwarded-for", b"198.51.100.1, 10.0.0.1"),
            (b"cf-connecting-ip", b"198.51.100.2"),
        ],
    )
    assert get_client_ip(req) == "203.0.113.195"


def test_get_client_ip_falls_back_when_no_client():
    """Verify that get_client_ip falls back to 'unknown' when request.client is None."""
    req = _make_request(client_host=None)
    assert get_client_ip(req) == "unknown"


def test_get_client_ip_falls_back_when_no_client_even_with_forwarded_headers():
    """Verify that get_client_ip falls back to 'unknown' when request.client is None even if forwarded headers exist."""
    req = _make_request(
        client_host=None,
        headers=[(b"x-forwarded-for", b"198.51.100.1")],
    )
    assert get_client_ip(req) == "unknown"


@pytest.mark.anyio
@pytest.mark.parametrize("trusted,expected", [(True, True), (False, False)])
async def test_same_origin_uses_only_trusted_proxy_resolved_scheme(trusted, expected):
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    verdicts = []

    async def endpoint(scope, receive, send):
        verdicts.append(verify_same_origin(Request(scope)))

    scope = {
        "type": "http",
        "scheme": "http",
        "path": "/",
        "client": ("10.0.0.1", 1234),
        "headers": [(b"host", b"test"), (b"origin", b"https://test"), (b"x-forwarded-proto", b"https")],
    }
    middleware = ProxyHeadersMiddleware(endpoint, trusted_hosts=["10.0.0.1"] if trusted else [])
    await middleware(scope, None, None)
    assert verdicts == [expected]
