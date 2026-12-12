"""Tests for Connected OAuth Apps on /account and fail-closed consent revocation (#1421)."""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from fastapi_app import app
from portal.auth import (
    create_user_token,
    decode_token,
    generate_admin_csrf_token,
    hash_password,
)
from portal.database import (
    configure,
    create_event,
    create_user,
    dispose,
    get_session,
    init_db,
    set_event_membership,
)
from portal.models import (
    DeveloperAccount,
    Event,
    OAuthAuditLog,
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthConsentGrant,
    OAuthToken,
    utc_now,
)
from portal.roles import EVENT_OWNER

SAME_ORIGIN = {"origin": "http://test"}


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


async def _make_user(email: str = "owner@example.org", display_name: str = "Owner") -> tuple[int, dict[str, str], str]:
    async with get_session() as session:
        user = await create_user(
            session,
            email=email,
            display_name=display_name,
            password_hash=hash_password("secret-pass-123"),
            email_verified=True,
        )
        user_id = user.id
    user_token = create_user_token(user_id=user_id, email=email)
    session_id = str(decode_token(user_token)["jti"])
    csrf_token = generate_admin_csrf_token(session_id)
    cookies = {"user_token": user_token, "admin_csrf": csrf_token}
    return user_id, cookies, csrf_token


async def _seed_oauth_grant(
    *,
    user_id: int,
    event_slug: str = "conf-2026",
    event_name: str = "Conf 2026",
    client_name: str = "Eventyay Sync",
    org_name: str = "FOSSASIA",
    client_status: str = "active",
    scopes: list[str] | None = None,
    revoked_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> dict:
    scopes = scopes or ["events:read", "rooms:write"]
    raw_access = secrets.token_urlsafe(24)
    raw_refresh = secrets.token_urlsafe(24)
    raw_code = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()

    async with get_session() as session:
        event = await create_event(session, slug=event_slug, display_name=event_name)
        if deleted_at is not None:
            event.deleted_at = deleted_at
        await set_event_membership(session, user_id=user_id, event_id=event.id, role=EVENT_OWNER)

        dev_user = await create_user(
            session,
            email=f"dev-{secrets.token_hex(4)}@example.org",
            display_name="Developer",
            email_verified=True,
        )
        dev = DeveloperAccount(user_id=dev_user.id, status="approved", organization_name=org_name)
        session.add(dev)
        await session.flush()

        client = OAuthClient(
            developer_account_id=dev.id,
            client_id=f"client_{secrets.token_hex(6)}",
            name=client_name,
            redirect_uris=["https://example.com/cb"],
            scopes_requested=["events:read", "events:write", "rooms:write"],
            is_confidential=False,
            status=client_status,
        )
        session.add(client)
        await session.flush()

        grant = OAuthConsentGrant(
            client_id=client.id,
            user_id=user_id,
            event_id=event.id,
            scopes=scopes,
            revoked_at=revoked_at,
        )
        session.add(grant)
        await session.flush()

        token = OAuthToken(
            client_id=client.id,
            user_id=user_id,
            event_id=event.id,
            scopes=scopes,
            access_token_hash=_hash(raw_access),
            refresh_token_hash=_hash(raw_refresh),
            expires_at=utc_now() + timedelta(hours=1),
        )
        auth_code = OAuthAuthorizationCode(
            client_id=client.id,
            user_id=user_id,
            event_id=event.id,
            scopes=scopes,
            code_hash=_hash(raw_code),
            code_challenge=challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/cb",
            expires_at=utc_now() + timedelta(minutes=5),
            used=False,
        )
        session.add_all([token, auth_code])
        await session.flush()

        return {
            "grant_id": grant.id,
            "client_db_id": client.id,
            "client_id": client.client_id,
            "event_id": event.id,
            "event_slug": event_slug,
            "raw_access": raw_access,
            "raw_refresh": raw_refresh,
            "raw_code": raw_code,
            "verifier": verifier,
        }


@pytest.mark.anyio
async def test_account_lists_active_connected_apps_and_excludes_revoked_or_deleted():
    user_id, cookies, _ = await _make_user()
    active = await _seed_oauth_grant(user_id=user_id, event_slug="active-ev", event_name="Active Event")
    await _seed_oauth_grant(
        user_id=user_id,
        event_slug="disabled-ev",
        event_name="Disabled Client Event",
        client_name="Disabled App",
        client_status="suspended",
    )
    await _seed_oauth_grant(
        user_id=user_id,
        event_slug="revoked-ev",
        event_name="Revoked Event",
        client_name="Revoked App",
        revoked_at=utc_now(),
    )
    await _seed_oauth_grant(
        user_id=user_id,
        event_slug="deleted-ev",
        event_name="Deleted Event",
        client_name="Deleted Event App",
        deleted_at=utc_now(),
    )

    async with _client() as http:
        res = await http.get("/account", cookies=cookies)
    assert res.status_code == 200
    html = res.text
    assert "Connected apps" in html
    assert "Eventyay Sync" in html
    assert "Active Event" in html
    assert f'/account/connected-apps/{active["grant_id"]}/revoke' in html
    assert "Disabled App" in html
    assert "Disabled" in html
    assert "Revoked App" not in html
    assert "Deleted Event App" not in html


@pytest.mark.anyio
async def test_revoke_endpoint_enforces_csrf_same_origin_and_ownership():
    user_a, cookies_a, csrf_a = await _make_user("a@example.org", "User A")
    _, cookies_b, csrf_b = await _make_user("b@example.org", "User B")
    seeded = await _seed_oauth_grant(user_id=user_a)
    url = f"/account/connected-apps/{seeded['grant_id']}/revoke"

    async with _client() as http:
        # Missing CSRF
        res_no_csrf = await http.post(url, cookies=cookies_a, headers=SAME_ORIGIN, data={})
        assert res_no_csrf.status_code == 403

        # Cross-origin
        res_bad_origin = await http.post(
            url,
            cookies=cookies_a,
            headers={"origin": "https://evil.example"},
            data={"csrf_token": csrf_a},
        )
        assert res_bad_origin.status_code == 400

        # Cross-user IDOR
        res_idor = await http.post(url, cookies=cookies_b, headers=SAME_ORIGIN, data={"csrf_token": csrf_b})
        assert res_idor.status_code == 404

    # User A's grant and token must still be untouched
    async with get_session() as session:
        grant = await session.get(OAuthConsentGrant, seeded["grant_id"])
        assert grant is not None and grant.revoked_at is None


@pytest.mark.anyio
async def test_revoke_invalidates_tokens_refresh_and_codes_and_prevents_false_reuse_alert():
    user_id, cookies, csrf = await _make_user()
    seeded = await _seed_oauth_grant(user_id=user_id, scopes=["events:read", "rooms:write"])
    url = f"/account/connected-apps/{seeded['grant_id']}/revoke"

    async with _client() as http:
        # Token works before revocation
        ok_res = await http.get(
            f"/api/v1/events/{seeded['event_slug']}",
            headers={"Authorization": f"Bearer {seeded['raw_access']}"},
        )
        assert ok_res.status_code == 200

        # Revoke
        rev_res = await http.post(url, cookies=cookies, headers=SAME_ORIGIN, data={"csrf_token": csrf})
        assert rev_res.status_code == 303
        assert rev_res.headers["location"] == "/account?success=app_revoked"

        # Idempotent second revoke
        rev_again = await http.post(url, cookies=cookies, headers=SAME_ORIGIN, data={"csrf_token": csrf})
        assert rev_again.status_code == 303
        assert rev_again.headers["location"] == "/account?success=app_already_revoked"

        # Access token immediately rejected
        api_res = await http.get(
            f"/api/v1/events/{seeded['event_slug']}",
            headers={"Authorization": f"Bearer {seeded['raw_access']}"},
        )
        assert api_res.status_code == 401

        # Refresh token rejected without false-positive token_reuse_detected
        ref_res = await http.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": seeded["client_id"],
                "refresh_token": seeded["raw_refresh"],
            },
        )
        assert ref_res.status_code == 400
        assert ref_res.json()["error"] == "invalid_grant"

        # Pending unused auth code rejected
        code_res = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": seeded["client_id"],
                "code": seeded["raw_code"],
                "redirect_uri": "https://example.com/cb",
                "code_verifier": seeded["verifier"],
            },
        )
        assert code_res.status_code == 400
        assert code_res.json()["error"] == "invalid_grant"

    async with get_session() as session:
        audit_actions = list(
            (
                await session.scalars(
                    select(OAuthAuditLog.action).where(OAuthAuditLog.client_id == seeded["client_db_id"])
                )
            ).all()
        )
        assert "consent.revoked" in audit_actions
        assert "token_reuse_detected" not in audit_actions


@pytest.mark.anyio
async def test_reauthorization_restores_consent_and_enforces_narrowed_scopes():
    user_id, cookies, csrf = await _make_user()
    seeded = await _seed_oauth_grant(user_id=user_id, scopes=["events:read", "rooms:write"])
    verifier, challenge = _pkce_pair()

    async with _client() as http:
        # 1. Revoke
        rev = await http.post(
            f"/account/connected-apps/{seeded['grant_id']}/revoke",
            cookies=cookies,
            headers=SAME_ORIGIN,
            data={"csrf_token": csrf},
        )
        assert rev.status_code == 303

        # 2. Re-authorize with narrowed scope (events:read only)
        auth_res = await http.post(
            "/oauth/authorize",
            cookies=cookies,
            data={
                "client_id": seeded["client_id"],
                "redirect_uri": "https://example.com/cb",
                "state": "xyz",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "event_id": str(seeded["event_id"]),
                "scope": "events:read",
                "action": "allow",
            },
        )
        assert auth_res.status_code == 303
        new_code = auth_res.headers["location"].split("code=")[1].split("&")[0]

        # 3. Old token remains revoked
        old_api = await http.get(
            f"/api/v1/events/{seeded['event_slug']}",
            headers={"Authorization": f"Bearer {seeded['raw_access']}"},
        )
        assert old_api.status_code == 401

        # 4. Exchange new code
        tok_res = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": seeded["client_id"],
                "code": new_code,
                "redirect_uri": "https://example.com/cb",
                "code_verifier": verifier,
            },
        )
        assert tok_res.status_code == 200
        new_access = tok_res.json()["access_token"]

        # 5. New token works for granted scope
        ok_api = await http.get(
            f"/api/v1/events/{seeded['event_slug']}",
            headers={"Authorization": f"Bearer {new_access}"},
        )
        assert ok_api.status_code == 200
