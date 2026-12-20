"""Tests for the developer dashboard form endpoints.

Covers:
- Input validation when applying for developer access
- Input validation when registering an OAuth client (app name, redirect URIs)
- CSRF and account-status guards on client registration
"""

from __future__ import annotations

import hashlib
import os
import secrets

os.environ["BOOTH_ACCESS_TOKEN"] = ""

import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from portal.auth import create_user_token, hash_password
from portal.config import settings
from portal.database import configure, create_event, create_user, dispose, get_session, init_db
from portal.models import DeveloperAccount, Event, EventMembership, OAuthAuditLog, OAuthClient, OAuthToken
from portal.routers.developer import (
    MAX_NAME_LENGTH,
    MAX_REDIRECT_URI_LENGTH,
    MAX_REDIRECT_URIS,
    parse_redirect_uris,
)

CSRF = "csrf-test-token"


@pytest.fixture
async def setup_db(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "http://test")
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def _client():
    from httpx import ASGITransport, AsyncClient

    from fastapi_app import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"Origin": "http://test"})


async def _developer_cookies(account_status: str | None = "approved") -> dict[str, str]:
    """Create a user, optionally with a developer account, and return its dashboard cookies."""
    async with get_session() as s:
        user = await create_user(
            s,
            email=f"dev_{secrets.token_hex(4)}@test.com",
            display_name="Dev",
            password_hash=hash_password("securepass123"),
        )
        if account_status is not None:
            s.add(DeveloperAccount(user_id=user.id, status=account_status, organization_name="Acme"))
        await s.commit()
        token = create_user_token(user_id=user.id, email=user.email)
    return {"user_token": token, "dashboard_csrf": CSRF}


async def _stored_clients() -> list[OAuthClient]:
    async with get_session() as s:
        return list((await s.execute(select(OAuthClient))).scalars().all())


async def _register(cookies: dict[str, str], app_name: str, redirect_uris: str, csrf_token: str | None = None):
    token = csrf_token if csrf_token is not None else cookies.get("dashboard_csrf", CSRF)
    async with _client() as c:
        for k, v in cookies.items():
            c.cookies.set(k, v)
        return await c.post(
            "/api/developer/clients",
            data={"app_name": app_name, "redirect_uris": redirect_uris, "csrf_token": token},
        )


# ---------------------------------------------------------------------------
# Redirect URI parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("https://app.example/cb", ("https://app.example/cb",)),
        ("https://app.example/cb?tenant=1", ("https://app.example/cb?tenant=1",)),
        ("http://localhost/callback", ("http://localhost/callback",)),
        ("http://127.0.0.1:8080/cb", ("http://127.0.0.1:8080/cb",)),
        ("http://[::1]:8080/cb", ("http://[::1]:8080/cb",)),
        (" https://a.example/cb , https://b.example/cb ,", ("https://a.example/cb", "https://b.example/cb")),
        ("https://a.example/cb,https://a.example/cb", ("https://a.example/cb",)),
    ],
)
def test_parse_redirect_uris_accepts_valid_lists(raw, expected):
    assert parse_redirect_uris(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        " , ,",
        "not a url",
        "app.example/cb",
        "javascript:alert(document.cookie)",
        "ftp://app.example/cb",
        "https:///cb",
        "http://evil.example/cb",
        "http://localhost.evil.example/cb",
        "https://app.example/cb#fragment",
        "https://user:secret@app.example/cb",
        "https://app.example:notaport/cb",
        "https://app.example/c b",
        pytest.param("https://app.example/" + "a" * MAX_REDIRECT_URI_LENGTH, id="too-long"),
        pytest.param(",".join(f"https://app{i}.example/cb" for i in range(MAX_REDIRECT_URIS + 1)), id="too-many"),
    ],
)
def test_parse_redirect_uris_rejects_unusable_lists(raw):
    with pytest.raises(ValueError):
        parse_redirect_uris(raw)


# ---------------------------------------------------------------------------
# POST /api/developer/clients
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_register_client_with_valid_redirect_uris(setup_db):
    cookies = await _developer_cookies()

    resp = await _register(cookies, "  My Plugin  ", "https://app.example/cb, http://localhost:3000/cb")

    assert resp.status_code == 200
    assert b"App Created Successfully" in resp.content
    (client,) = await _stored_clients()
    assert client.name == "My Plugin"
    assert client.redirect_uris == ["https://app.example/cb", "http://localhost:3000/cb"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "redirect_uris, reason",
    [
        ("", b"Enter at least one redirect URI."),
        (",,", b"Enter at least one redirect URI."),
        ("not a url", b"it contains spaces or control characters"),
        ("app.example/cb", b"it must start with https://"),
        ("javascript:alert(1)", b"it must start with https://"),
        ("http://evil.example/cb", b"http is only allowed for localhost"),
        ("https://app.example/cb#frag", b"it must not contain a fragment"),
        ("https://user:pw@app.example/cb", b"it must not contain a username or password"),
        pytest.param(
            "https://app.example/" + "a" * MAX_REDIRECT_URI_LENGTH, b"it is longer than 500 characters", id="too-long"
        ),
        ("https://ok.example/cb, http://evil.example/cb", b"http is only allowed for localhost"),
    ],
)
async def test_register_client_rejects_invalid_redirect_uris(redirect_uris, reason, setup_db):
    cookies = await _developer_cookies()

    resp = await _register(cookies, "My Plugin", redirect_uris)

    assert resp.status_code == 400
    assert reason in resp.content
    assert b"App Created Successfully" not in resp.content
    assert await _stored_clients() == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "app_name, reason",
    [
        pytest.param("", b"App name cannot be empty.", id="empty"),
        pytest.param("   ", b"App name cannot be empty.", id="blank"),
        pytest.param("n" * (MAX_NAME_LENGTH + 1), b"App name must be 200 characters or fewer.", id="too-long"),
        pytest.param("My\x00Plugin", b"App name contains characters that are not allowed.", id="nul"),
        pytest.param("My\nPlugin", b"App name contains characters that are not allowed.", id="newline"),
    ],
)
async def test_register_client_rejects_invalid_app_name(app_name, reason, setup_db):
    cookies = await _developer_cookies()

    resp = await _register(cookies, app_name, "https://app.example/cb")

    assert resp.status_code == 400
    assert reason in resp.content
    assert await _stored_clients() == []


@pytest.mark.anyio
async def test_register_client_error_is_escaped_and_has_no_inline_styles(setup_db):
    cookies = await _developer_cookies()

    resp = await _register(cookies, "My Plugin", 'https://app.example/"><script>alert(1)</script>#x')

    assert resp.status_code == 400
    assert b"<script>alert(1)</script>" not in resp.content
    assert b"&lt;script&gt;" in resp.content
    assert not re.search(rb"\sstyle\s*=", resp.content, re.IGNORECASE)


@pytest.mark.anyio
async def test_register_client_requires_matching_csrf_token(setup_db):
    cookies = await _developer_cookies()

    resp = await _register(cookies, "My Plugin", "https://app.example/cb", csrf_token="wrong")

    assert resp.status_code == 403
    assert await _stored_clients() == []


@pytest.mark.anyio
@pytest.mark.parametrize("account_status", [None, "pending", "suspended", "rejected"])
async def test_register_client_requires_approved_account(account_status, setup_db):
    cookies = await _developer_cookies(account_status)

    async with _client() as c:
        for k, v in cookies.items():
            c.cookies.set(k, v)
        resp = await c.post(
            "/api/developer/clients",
            data={
                "app_name": "My Plugin",
                "redirect_uris": "https://app.example/cb",
                "csrf_token": cookies["dashboard_csrf"],
            },
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/developer"
    assert await _stored_clients() == []


# ---------------------------------------------------------------------------
# POST /api/developer/apply
# ---------------------------------------------------------------------------


async def _apply(cookies: dict[str, str], organization_name: str):
    csrf_token = cookies.get("dashboard_csrf", CSRF)
    async with _client() as c:
        for k, v in cookies.items():
            c.cookies.set(k, v)
        return await c.post(
            "/api/developer/apply",
            data={"organization_name": organization_name, "csrf_token": csrf_token},
            follow_redirects=False,
        )


async def _stored_accounts() -> list[DeveloperAccount]:
    async with get_session() as s:
        return list((await s.execute(select(DeveloperAccount))).scalars().all())


@pytest.mark.anyio
async def test_apply_creates_pending_account_with_trimmed_name(setup_db):
    cookies = await _developer_cookies(account_status=None)

    resp = await _apply(cookies, "  Eventyay Plugin  ")

    assert resp.status_code == 303
    (account,) = await _stored_accounts()
    assert account.status == "pending"
    assert account.organization_name == "Eventyay Plugin"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "organization_name, reason",
    [
        pytest.param("", b"Organization / project name cannot be empty.", id="empty"),
        pytest.param("   ", b"Organization / project name cannot be empty.", id="blank"),
        pytest.param(
            "o" * (MAX_NAME_LENGTH + 1), b"Organization / project name must be 200 characters or fewer.", id="too-long"
        ),
        pytest.param("Acme\x00Org", b"Organization / project name contains characters that are not allowed.", id="nul"),
    ],
)
async def test_apply_rejects_invalid_organization_name(organization_name, reason, setup_db):
    cookies = await _developer_cookies(account_status=None)

    resp = await _apply(cookies, organization_name)

    assert resp.status_code == 400
    assert reason in resp.content
    assert b"Apply for Developer Access" in resp.content
    assert await _stored_accounts() == []


# ---------------------------------------------------------------------------
# /oauth/authorize with clients registered before redirect URIs were validated
# ---------------------------------------------------------------------------


async def _store_client(redirect_uri: str) -> str:
    """Insert an OAuth client directly, bypassing the dashboard validation."""
    async with get_session() as s:
        account = (await s.execute(select(DeveloperAccount))).scalars().one()
        s.add(
            OAuthClient(
                developer_account_id=account.id,
                client_id="client_legacy",
                name="Legacy",
                redirect_uris=[redirect_uri],
            )
        )
        await s.commit()
    return "client_legacy"


async def _deny(cookies: dict[str, str], client_id: str, redirect_uri: str):
    async with _client() as c:
        return await c.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": "S",
                "code_challenge": "x",
                "code_challenge_method": "S256",
                "event_id": 1,
                "scope": "events:read",
                "action": "deny",
            },
            cookies=cookies,
            follow_redirects=False,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stored",
    [
        "not a url",
        "/relative/cb",
        "javascript:alert(1)",
        "https:///cb",
        "https://app.example:70000/cb",
        "https://app.example:notaport/cb",
    ],
)
async def test_authorize_refuses_stored_redirect_uri_that_is_not_an_absolute_http_url(stored, setup_db):
    cookies = await _developer_cookies()
    client_id = await _store_client(stored)

    resp = await _deny(cookies, client_id, stored)
    assert resp.status_code == 400
    assert "location" not in resp.headers

    async with _client() as c:
        resp = await c.get(
            "/oauth/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": stored,
                "response_type": "code",
                "code_challenge": "x",
                "code_challenge_method": "S256",
                "event": "testcon",
            },
            cookies=cookies,
            follow_redirects=False,
        )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid redirect_uri."


@pytest.mark.anyio
@pytest.mark.parametrize("stored", ["https://app.example/cb", "http://staging.internal/cb"])
async def test_authorize_still_redirects_to_stored_http_urls(stored, setup_db):
    """Plain http on a remote host is no longer accepted for new apps, but existing ones keep working."""
    cookies = await _developer_cookies()
    client_id = await _store_client(stored)

    resp = await _deny(cookies, client_id, stored)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"{stored}?error=access_denied&state=S"


@pytest.mark.anyio
async def test_developer_dashboard_apps_table_has_four_headers_and_cells(setup_db):
    """Ensure the Apps table header has 4 columns matching the 4 row cells."""
    cookies = await _developer_cookies()
    reg_resp = await _register(cookies, "Test App", "https://app.example/cb")
    assert reg_resp.status_code == 200

    async with _client() as c:
        resp = await c.get("/developer", cookies=cookies)
    assert resp.status_code == 200

    # Scope strictly to the Apps table
    match = re.search(r'<table class="data-table dev-table">.*?</table>', resp.text, re.DOTALL)
    assert match is not None, "Apps table was not rendered"
    apps_table_html = match.group(0)
    assert "dev-client-name" in apps_table_html

    # Verify header has 4 columns matching data row cells
    thead_match = re.search(r"<thead>(.*?)</thead>", apps_table_html, re.DOTALL)
    assert thead_match is not None
    headers = re.findall(r"<th\b[^>]*>(.*?)</th>", thead_match.group(1), re.DOTALL)
    header_texts = [re.sub(r"<[^>]+>", "", h).strip() for h in headers]
    assert header_texts == ["Name", "Client ID", "Status", "Actions"]
    assert len(headers) == 4

    tbody_match = re.search(r"<tbody>(.*?)</tbody>", apps_table_html, re.DOTALL)
    assert tbody_match is not None
    rows = re.findall(r'<tr class="dev-row">(.*?)</tr>', tbody_match.group(1), re.DOTALL)
    assert len(rows) == 1
    cells = re.findall(r"<td\b[^>]*>", rows[0])
    assert len(cells) == 4


@pytest.mark.anyio
@pytest.mark.parametrize("forwarded_proto, secure", [("https", True), (None, False)])
async def test_dashboard_csrf_cookie_secure_flag_follows_scheme(setup_db, monkeypatch, forwarded_proto, secure):
    monkeypatch.setattr(settings, "public_base_url", "http://localhost:8000")
    cookies = {"user_token": (await _developer_cookies())["user_token"]}
    headers = {"x-forwarded-proto": forwarded_proto} if forwarded_proto else {}

    async with _client() as c:
        resp = await c.get("/developer", cookies=cookies, headers=headers)

    cookie = next(v for k, v in resp.headers.multi_items() if k == "set-cookie" and v.startswith("dashboard_csrf="))
    assert ("Secure" in cookie) is secure
    assert "HttpOnly" in cookie


# ---------------------------------------------------------------------------
# Dashboard dialogs (#1243)
# ---------------------------------------------------------------------------


class _InlineScripts(HTMLParser):
    """Collect every script without a `src`, whatever its case or spacing."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "script" and "src" not in attributes:
            self.found.append(attributes)


def _assert_labelled_dialog(html: str, dialog_id: str, title: str) -> None:
    # A div never matches the dialog-only :not([open]) rule in admin.css, so the popups must be dialogs.
    tag = re.search(rf'<(\w+) id="{dialog_id}"[^>]*>', html)
    assert tag is not None and tag.group(1) == "dialog", dialog_id
    assert " open" not in tag.group(0), "showModal() opens it; an open attribute would make it non-modal"
    label = re.search(r'aria-labelledby="([^"]+)"', tag.group(0))
    assert label is not None, dialog_id
    assert re.search(rf'id="{label.group(1)}"[^>]*>{title}<', html), dialog_id


@pytest.mark.anyio
async def test_dashboard_create_app_popup_is_a_dialog_driven_by_developer_js(setup_db):
    cookies = await _developer_cookies()
    assert (await _register(cookies, "My Plugin", "https://app.example/cb")).status_code == 200
    (client,) = await _stored_clients()

    async with _client() as c:
        resp = await c.get("/developer", cookies=cookies)

    assert resp.status_code == 200
    _assert_labelled_dialog(resp.text, "modal-create-app", "Create OAuth Client")
    assert 'id="modal-new-secret"' not in resp.text
    assert re.search(r'<script type="module" src="[^"]*/js/developer\.js\?v=', resp.text)
    scripts = _InlineScripts()
    scripts.feed(resp.text)
    assert scripts.found == [], "no inline scripts"
    assert "onclick=" not in resp.text
    assert re.search(rf'<button type="button" class="copy-wrapper" data-copy-text="{client.client_id}">', resp.text)


@pytest.mark.anyio
async def test_new_secret_popup_is_a_dialog_with_copy_buttons(setup_db):
    cookies = await _developer_cookies()

    resp = await _register(cookies, "My Plugin", "https://app.example/cb")

    assert resp.status_code == 200
    _assert_labelled_dialog(resp.text, "modal-new-secret", "App Created Successfully")
    (client,) = await _stored_clients()
    secret = re.search(r'data-copy-text="(secret_[^"]+)"', resp.text).group(1)
    assert hashlib.sha256(secret.encode()).hexdigest() == client.client_secret_hash
    assert re.search(rf'<button type="button" class="[^"]*copy-wrapper" data-copy-text="{client.client_id}"', resp.text)
    assert "onclick=" not in resp.text


# ---------------------------------------------------------------------------
# POST /api/developer/clients/{client_id}/rotate-secret (#1368)
# ---------------------------------------------------------------------------


async def _rotate(
    cookies: dict[str, str],
    client_id: str,
    csrf_token: str | None = None,
    expected_secret_fingerprint: str | None = None,
    follow_redirects: bool = True,
):
    token = csrf_token if csrf_token is not None else cookies.get("dashboard_csrf", CSRF)
    async with _client() as c:
        for k, v in cookies.items():
            c.cookies.set(k, v)
        data = {"csrf_token": token}
        if expected_secret_fingerprint is not None:
            data["expected_secret_fingerprint"] = expected_secret_fingerprint
        return await c.post(
            f"/api/developer/clients/{client_id}/rotate-secret",
            data=data,
            follow_redirects=follow_redirects,
        )


@pytest.mark.anyio
async def test_rotate_client_secret_success(setup_db):
    cookies = await _developer_cookies()
    reg_resp = await _register(cookies, "My Rotated App", "https://app.example/cb")
    assert reg_resp.status_code == 200

    (client,) = await _stored_clients()
    old_secret = re.search(r'data-copy-text="(secret_[^"]+)"', reg_resp.text).group(1)
    old_hash = client.client_secret_hash
    assert hashlib.sha256(old_secret.encode()).hexdigest() == old_hash

    # Rotate the secret
    resp = await _rotate(cookies, client.client_id)
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "no-store"
    assert "Client Secret Rotated" in resp.text
    assert f"The secret for OAuth Client <strong>{client.name}</strong> has been rotated." in resp.text

    # Verify modal dialog properties
    _assert_labelled_dialog(resp.text, "modal-new-secret", "Client Secret Rotated")

    new_secret = re.search(r'data-copy-text="(secret_[^"]+)"', resp.text).group(1)
    assert new_secret != old_secret

    # Verify database update
    (updated_client,) = await _stored_clients()
    new_hash = hashlib.sha256(new_secret.encode()).hexdigest()
    assert updated_client.client_secret_hash == new_hash
    assert updated_client.client_secret_hash != old_hash

    # Verify audit log entry
    async with get_session() as s:
        audit = (
            (
                await s.execute(
                    select(OAuthAuditLog).where(
                        OAuthAuditLog.client_id == client.id,
                        OAuthAuditLog.action == "client.secret_rotated",
                    )
                )
            )
            .scalars()
            .first()
        )
        assert audit is not None
        assert audit.status_code == 303
        assert audit.request_path == f"/api/developer/clients/{client.client_id}/rotate-secret"


@pytest.mark.anyio
async def test_rotate_client_secret_invalid_csrf(setup_db):
    cookies = await _developer_cookies()
    await _register(cookies, "App 1", "https://app.example/cb")
    (client,) = await _stored_clients()

    resp = await _rotate(cookies, client.client_id, csrf_token="wrong-csrf", follow_redirects=False)
    assert resp.status_code == 403
    assert resp.json().get("detail") == "Invalid CSRF token"


@pytest.mark.anyio
async def test_rotate_client_secret_cross_account_forbidden(setup_db):
    cookies_a = await _developer_cookies()
    await _register(cookies_a, "Dev A App", "https://app.example/cb")
    (client_a,) = await _stored_clients()

    # Create separate developer account B
    async with get_session() as s:
        user_b = await create_user(
            s, email="dev_b@test.com", display_name="Dev B", password_hash=hash_password("securepass123")
        )
        s.add(DeveloperAccount(user_id=user_b.id, status="approved", organization_name="Other Org"))
        await s.commit()
        token_b = create_user_token(user_id=user_b.id, email=user_b.email)
    cookies_b = {"user_token": token_b, "dashboard_csrf": CSRF}

    # Developer B attempts to rotate Developer A's client
    resp = await _rotate(cookies_b, client_a.client_id, follow_redirects=False)
    assert resp.status_code == 404
    assert resp.json().get("detail") == "OAuth client not found"


@pytest.mark.anyio
async def test_rotate_client_secret_unapproved_account_redirects(setup_db):
    cookies = await _developer_cookies(account_status="pending")
    resp = await _rotate(cookies, "client_any", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/developer"


@pytest.mark.anyio
async def test_rotate_client_secret_public_client_rejected(setup_db):
    cookies = await _developer_cookies()
    async with get_session() as s:
        dev_result = await s.execute(select(DeveloperAccount))
        dev = dev_result.scalars().first()
        public_client = OAuthClient(
            developer_account_id=dev.id,
            client_id="client_public_test",
            name="Public SPA App",
            is_confidential=False,
            redirect_uris=["https://spa.example/cb"],
            scopes_requested=["events:write"],
        )
        s.add(public_client)
        await s.commit()

    resp = await _rotate(cookies, "client_public_test")
    assert resp.status_code == 400
    assert resp.json().get("detail") == "Public clients do not have a client secret"


@pytest.mark.anyio
async def test_rotate_client_secret_nonexistent_client_returns_404(setup_db):
    cookies = await _developer_cookies()
    resp = await _rotate(cookies, "client_nonexistent")
    assert resp.status_code == 404
    assert resp.json().get("detail") == "OAuth client not found"


@pytest.mark.anyio
async def test_rotate_client_secret_invalidates_old_and_accepts_new(setup_db):
    cookies = await _developer_cookies()
    reg_resp = await _register(cookies, "Token Test App", "https://app.example/cb")
    (client,) = await _stored_clients()
    old_secret = re.search(r'data-copy-text="(secret_[^"]+)"', reg_resp.text).group(1)

    # Rotate secret
    rot_resp = await _rotate(cookies, client.client_id)
    new_secret = re.search(r'data-copy-text="(secret_[^"]+)"', rot_resp.text).group(1)

    # 1. Attempt token exchange with old secret -> fails authentication (HTTP 401 invalid_client)
    async with _client() as http:
        resp_old = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client.client_id,
                "client_secret": old_secret,
                "code": "any_code",
                "code_verifier": "any_verifier",
                "redirect_uri": "https://app.example/cb",
            },
        )
    assert resp_old.status_code == 401
    assert resp_old.json().get("error") == "invalid_client"

    # 2. Attempt token exchange with new secret -> passes client authentication (fails on code with invalid_grant)
    async with _client() as http:
        resp_new = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client.client_id,
                "client_secret": new_secret,
                "code": "any_code",
                "code_verifier": "any_verifier",
                "redirect_uri": "https://app.example/cb",
            },
        )
    assert resp_new.status_code == 400
    assert resp_new.json().get("error") == "invalid_grant"


@pytest.mark.anyio
async def test_active_access_tokens_survive_secret_rotation(setup_db):
    cookies = await _developer_cookies()
    await _register(cookies, "Survival App", "https://app.example/cb")
    (client,) = await _stored_clients()

    raw_token = "valid_bearer_token_123"
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

    async with get_session() as s:
        dev_account = (await s.execute(select(DeveloperAccount))).scalars().first()
        event = await create_event(s, slug="survival-event", display_name="Survival Event")
        token_record = OAuthToken(
            client_id=client.id,
            user_id=dev_account.user_id,
            event_id=event.id,
            scopes=["events:read"],
            access_token_hash=token_hash,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        s.add(token_record)
        s.add(EventMembership(user_id=dev_account.user_id, event_id=event.id, role="event_owner"))
        await s.commit()

    # Verify token works before rotation
    async with _client() as http:
        resp_before = await http.get(f"/api/v1/events/{event.slug}", headers={"Authorization": f"Bearer {raw_token}"})
    assert resp_before.status_code == 200

    old_hash = client.client_secret_hash
    assert old_hash is not None

    # Rotate client secret
    rotation_response = await _rotate(cookies, client.client_id)
    assert rotation_response.status_code == 200

    # Assert secret hash actually changed during rotation (#1368 review comment 5)
    (updated_client,) = await _stored_clients()
    assert updated_client.client_secret_hash != old_hash

    # Verify token still works after rotation
    async with _client() as http:
        resp_after = await http.get(f"/api/v1/events/{event.slug}", headers={"Authorization": f"Bearer {raw_token}"})
    assert resp_after.status_code == 200


@pytest.mark.anyio
async def test_dashboard_ui_shows_rotate_secret_button_for_confidential_client(setup_db):
    cookies = await _developer_cookies()
    await _register(cookies, "Confidential App", "https://app.example/cb")
    (client,) = await _stored_clients()

    async with _client() as c:
        resp = await c.get("/developer", cookies=cookies)

    assert resp.status_code == 200
    assert f'action="/api/developer/clients/{client.client_id}/rotate-secret"' in resp.text
    assert 'name="expected_secret_fingerprint"' in resp.text
    assert client.client_secret_hash not in resp.text
    assert "Rotate Secret" in resp.text
    assert "onclick=" not in resp.text
    assert "onsubmit=" not in resp.text

    scripts = _InlineScripts()
    scripts.feed(resp.text)
    assert scripts.found == [], "no inline scripts"


@pytest.mark.anyio
async def test_rotate_client_secret_concurrent_conflict(setup_db):
    cookies = await _developer_cookies()
    await _register(cookies, "Conflict App", "https://app.example/cb")
    (client,) = await _stored_clients()

    async with _client() as c:
        dash = await c.get("/developer", cookies=cookies)
    fp_match = re.search(r'name="expected_secret_fingerprint"\s+value="([^"]+)"', dash.text)
    assert fp_match is not None
    old_fingerprint = fp_match.group(1)

    # Simulate concurrent modification to client_secret_hash in DB before CAS update executes
    async with get_session() as s:
        await s.execute(
            update(OAuthClient)
            .where(OAuthClient.id == client.id)
            .values(client_secret_hash="concurrently_updated_hash")
        )
        await s.commit()

    # The CAS update expects the old fingerprint, which no longer matches, raising HTTP 409 Conflict
    async with _client() as c:
        for k, v in cookies.items():
            c.cookies.set(k, v)
        resp = await c.post(
            f"/api/developer/clients/{client.client_id}/rotate-secret",
            data={"csrf_token": cookies["dashboard_csrf"], "expected_secret_fingerprint": old_fingerprint},
            follow_redirects=False,
        )
    assert resp.status_code == 409
    assert "conflict" in resp.json().get("detail", "").lower()


@pytest.mark.anyio
async def test_rotate_client_secret_refresh_does_not_rotate_again(setup_db):
    cookies = await _developer_cookies()
    await _register(cookies, "PRG App", "https://app.example/cb")
    (client,) = await _stored_clients()

    # First: perform rotation (POST) which returns 303 Redirect to /developer?rotated=<handle> with its own cookie
    async with _client() as c:
        for k, v in cookies.items():
            c.cookies.set(k, v)
        post_resp = await c.post(
            f"/api/developer/clients/{client.client_id}/rotate-secret",
            data={"csrf_token": cookies["dashboard_csrf"]},
            follow_redirects=False,
        )
        assert post_resp.status_code == 303
        location = post_resp.headers["location"]
        assert location.startswith("/developer?rotated=")
        handle = location.split("rotated=", 1)[1]
        assert f"dev_flash_secret_{handle}" in post_resp.cookies

        # Follow redirect (GET /developer?rotated=<handle>) carrying the flash cookie
        get_resp1 = await c.get(location)
        assert get_resp1.status_code == 200
        assert "Client Secret Rotated" in get_resp1.text

        (updated_client_1,) = await _stored_clients()
        hash_after_first = updated_client_1.client_secret_hash

        # Refresh /developer?rotated=<handle>: flash cookie was consumed, secret is not re-shown
        get_resp2 = await c.get(location)
        assert get_resp2.status_code == 200
        assert "Client Secret Rotated" not in get_resp2.text

        # The secret in DB must NOT have been rotated again
        (updated_client_2,) = await _stored_clients()
        assert updated_client_2.client_secret_hash == hash_after_first


@pytest.mark.anyio
async def test_rotate_client_secret_overlapping_rotations_preserve_both_secrets(setup_db):
    cookies = await _developer_cookies()
    reg1 = await _register(cookies, "App 1", "https://app1.example/cb")
    reg2 = await _register(cookies, "App 2", "https://app2.example/cb")
    assert reg1.status_code == 200 and reg2.status_code == 200

    clients = await _stored_clients()
    client1 = next(c for c in clients if c.name == "App 1")
    client2 = next(c for c in clients if c.name == "App 2")

    # Send two overlapping rotations using the EXACT same initial cookie state
    # (neither POST sees the other's Set-Cookie header).
    r1 = await _rotate(cookies, client1.client_id, follow_redirects=False)
    r2 = await _rotate(cookies, client2.client_id, follow_redirects=False)
    assert r1.status_code == 303 and r2.status_code == 303

    loc1 = r1.headers["location"]
    loc2 = r2.headers["location"]
    assert loc1 != loc2
    assert loc1.startswith("/developer?rotated=") and loc2.startswith("/developer?rotated=")

    handle1 = loc1.split("rotated=", 1)[1]
    handle2 = loc2.split("rotated=", 1)[1]
    cookie1 = f"dev_flash_secret_{handle1}"
    cookie2 = f"dev_flash_secret_{handle2}"
    assert cookie1 in r1.cookies and cookie2 in r2.cookies

    async with _client() as c:
        for k, v in cookies.items():
            c.cookies.set(k, v)
        # Browser receives both Set-Cookie responses from the overlapping rotations (path="/developer")
        c.cookies.set(cookie1, r1.cookies[cookie1], path="/developer")
        c.cookies.set(cookie2, r2.cookies[cookie2], path="/developer")

        # First tab follows its own redirect: shows client 1 and consumes only cookie 1
        get1 = await c.get(loc1)
        assert get1.status_code == 200
        assert f"The secret for OAuth Client <strong>{client1.name}</strong> has been rotated." in get1.text
        secret1 = re.search(r'data-copy-text="(secret_[^"]+)"', get1.text).group(1)

        # Refreshing tab 1 must NOT steal client 2's pending secret
        get1_refresh = await c.get(loc1)
        assert get1_refresh.status_code == 200
        assert "Client Secret Rotated" not in get1_refresh.text

        # Second tab follows its own redirect: shows client 2 and consumes cookie 2
        get2 = await c.get(loc2)
        assert get2.status_code == 200
        assert f"The secret for OAuth Client <strong>{client2.name}</strong> has been rotated." in get2.text
        secret2 = re.search(r'data-copy-text="(secret_[^"]+)"', get2.text).group(1)

        # Both distinct secrets match the committed hashes in the database
        updated_clients = {cl.client_id: cl for cl in await _stored_clients()}
        assert hashlib.sha256(secret1.encode()).hexdigest() == updated_clients[client1.client_id].client_secret_hash
        assert hashlib.sha256(secret2.encode()).hexdigest() == updated_clients[client2.client_id].client_secret_hash

        # Both handles are now consumed
        get3 = await c.get("/developer")
        assert get3.status_code == 200
        assert "Client Secret Rotated" not in get3.text


@pytest.mark.anyio
async def test_rotate_client_secret_drops_stale_pending_secret_and_shows_other(setup_db):
    cookies = await _developer_cookies()
    reg1 = await _register(cookies, "App Stale", "https://app1.example/cb")
    reg2 = await _register(cookies, "App Valid", "https://app2.example/cb")
    assert reg1.status_code == 200 and reg2.status_code == 200

    clients = await _stored_clients()
    client1 = next(c for c in clients if c.name == "App Stale")
    client2 = next(c for c in clients if c.name == "App Valid")

    async with _client() as c:
        for k, v in cookies.items():
            c.cookies.set(k, v)

        # Rotate App Valid first, then App Stale (so App Stale becomes latest_client_id)
        r_valid = await c.post(
            f"/api/developer/clients/{client2.client_id}/rotate-secret",
            data={"csrf_token": cookies["dashboard_csrf"]},
            follow_redirects=False,
        )
        assert r_valid.status_code == 303

        r_stale = await c.post(
            f"/api/developer/clients/{client1.client_id}/rotate-secret",
            data={"csrf_token": cookies["dashboard_csrf"]},
            follow_redirects=False,
        )
        assert r_stale.status_code == 303

        # Simulate App Stale being rotated again from another browser (making the pending cookie entry stale)
        r_other_browser = await _rotate(cookies, client1.client_id, follow_redirects=False)
        assert r_other_browser.status_code == 303

        # GET /developer in the original session must drop the stale App Stale entry and show App Valid immediately
        get1 = await c.get("/developer")
        assert get1.status_code == 200
        assert f"The secret for OAuth Client <strong>{client2.name}</strong> has been rotated." in get1.text

        # Cookie must be deleted now (not kept alive with the stale entry)
        get2 = await c.get("/developer")
        assert get2.status_code == 200
        assert "Client Secret Rotated" not in get2.text


@pytest.mark.anyio
async def test_rotate_client_secret_preserves_original_issue_time_across_reloads(setup_db, monkeypatch):
    import time as time_mod

    now = [1_700_000_000.0]
    monkeypatch.setattr(time_mod, "time", lambda: now[0])

    cookies = await _developer_cookies()
    reg1 = await _register(cookies, "App First", "https://app1.example/cb")
    reg2 = await _register(cookies, "App Second", "https://app2.example/cb")
    assert reg1.status_code == 200 and reg2.status_code == 200

    clients = await _stored_clients()
    client1 = next(c for c in clients if c.name == "App First")
    client2 = next(c for c in clients if c.name == "App Second")

    async with _client() as c:
        for k, v in cookies.items():
            c.cookies.set(k, v)

        # Rotate App First at t=0, then App Second at t=10
        r1 = await c.post(
            f"/api/developer/clients/{client1.client_id}/rotate-secret",
            data={"csrf_token": cookies["dashboard_csrf"]},
            follow_redirects=False,
        )
        assert r1.status_code == 303

        now[0] += 10.0
        r2 = await c.post(
            f"/api/developer/clients/{client2.client_id}/rotate-secret",
            data={"csrf_token": cookies["dashboard_csrf"]},
            follow_redirects=False,
        )
        assert r2.status_code == 303

        # Load at t=20: App Second is shown; App First remains with original issued_at (t=0)
        now[0] += 10.0
        get1 = await c.get("/developer")
        assert get1.status_code == 200
        assert f"The secret for OAuth Client <strong>{client2.name}</strong> has been rotated." in get1.text

        # Advance past 60s from App First's original issue time (t=65, even though only 45s after get1 re-encryption)
        now[0] += 45.0
        get2 = await c.get("/developer")
        assert get2.status_code == 200
        assert "Client Secret Rotated" not in get2.text


@pytest.mark.anyio
async def test_rotate_client_secret_rejects_cross_origin_and_missing_origin(setup_db):
    from httpx import ASGITransport, AsyncClient

    from fastapi_app import app

    cookies = await _developer_cookies()
    await _register(cookies, "Origin App", "https://app.example/cb")
    (client,) = await _stored_clients()
    old_hash = client.client_secret_hash

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as raw_client:
        for k, v in cookies.items():
            raw_client.cookies.set(k, v)

        # Missing Origin / Referer
        resp_missing = await raw_client.post(
            f"/api/developer/clients/{client.client_id}/rotate-secret",
            data={"csrf_token": cookies["dashboard_csrf"]},
            follow_redirects=False,
        )
        assert resp_missing.status_code == 403

        # Cross-origin Origin
        resp_evil = await raw_client.post(
            f"/api/developer/clients/{client.client_id}/rotate-secret",
            data={"csrf_token": cookies["dashboard_csrf"]},
            headers={"Origin": "https://evil.example"},
            follow_redirects=False,
        )
        assert resp_evil.status_code == 403

    (unchanged,) = await _stored_clients()
    assert unchanged.client_secret_hash == old_hash
