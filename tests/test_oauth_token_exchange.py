"""Tests for the OAuth /oauth/token endpoint (PR #602).

Covers:
- Invalid client (nonexistent, inactive)
- Unsupported grant type
- Expired authorization code
- Successful authorization-code exchange (tokens, audit, code marked used, TTL, scopes)
- Refresh-token family isolation: reuse of a compromised token only revokes its
  own chain; an independent family for the same client/user/event survives.
- Rollback: a failure after the code is claimed must not leave the DB partially
  updated (code permanently used, orphaned token, orphaned audit row).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import Update, select
from sqlalchemy.ext.asyncio import AsyncSession

from portal.database import configure, create_event, create_user, dispose, get_session, init_db
from portal.models import DeveloperAccount, OAuthAuthorizationCode, OAuthClient, OAuthToken


@pytest.fixture(autouse=True)
async def setup_db():
    """Set up and tear down in-memory test database."""
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def _pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) using S256."""
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def _hash(token: str) -> str:
    """Return SHA-256 hexadecimal hash of token."""
    return hashlib.sha256(token.encode()).hexdigest()


def _client():
    """Return an async test client bound to the FastAPI application."""
    from httpx import ASGITransport, AsyncClient

    from fastapi_app import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed_authorization_code(client_id: str, *, with_family: bool = False) -> dict[str, str]:
    """Create a public client and one live authorization code for it."""
    async with get_session() as s:
        user = await create_user(s, email=f"{client_id}@example.com", display_name=client_id)
        event = await create_event(s, slug=f"{client_id}-event", display_name=client_id)
        dev = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(
            developer_account_id=dev.id,
            client_id=client_id,
            name=client_id,
            is_confidential=False,
            scopes_requested=["events:read"],
        )
        s.add(client)
        await s.flush()

        raw_code = secrets.token_urlsafe(32)
        verifier, challenge = _pkce_pair()
        s.add(
            OAuthAuthorizationCode(
                client_id=client.id,
                user_id=user.id,
                event_id=event.id,
                scopes=["events:read"],
                code_hash=_hash(raw_code),
                redirect_uri="https://example.com/cb",
                code_challenge=challenge,
                code_challenge_method="S256",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                used=False,
            )
        )
        if with_family:
            # A rotated family for the same user, grant and client must survive a rejected exchange.
            parent_id = None
            for revoked in (True, False):
                token = OAuthToken(
                    client_id=client.id,
                    user_id=user.id,
                    event_id=event.id,
                    scopes=["events:read"],
                    access_token_hash=_hash(secrets.token_urlsafe(32)),
                    refresh_token_hash=_hash(secrets.token_urlsafe(32)),
                    parent_token_id=parent_id,
                    revoked=revoked,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                )
                s.add(token)
                await s.flush()
                parent_id = token.id
        await s.commit()

    return {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": raw_code,
        "redirect_uri": "https://example.com/cb",
        "code_verifier": verifier,
    }


async def _token_snapshot():
    """Capture persisted token identities, credentials and rotation state across all clients."""
    async with get_session() as s:
        result = await s.execute(select(OAuthToken.__table__).order_by(OAuthToken.id))
        return result.all()


# ---------------------------------------------------------------------------
# A. Invalid client
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_token_exchange_nonexistent_client():
    """Requesting a token with a client_id that does not exist returns invalid_client."""
    async with _client() as http:
        response = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "does-not-exist",
                "code": "irrelevant",
                "redirect_uri": "https://example.com/cb",
                "code_verifier": "irrelevant",
            },
        )
    assert response.status_code == 400
    body = response.json()
    assert body.get("error") == "invalid_client"
    assert "traceback" not in str(body).lower()
    assert "sqlalchemy" not in str(body).lower()


@pytest.mark.anyio
async def test_token_exchange_inactive_client():
    """Requesting a token with an inactive client returns invalid_client."""
    from portal.database import create_user, get_session
    from portal.models import DeveloperAccount, OAuthClient

    async with get_session() as s:
        user = await create_user(s, email="dev2@example.com", display_name="Dev2")
        dev = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(
            developer_account_id=dev.id,
            client_id="inactive-client",
            name="Inactive",
            status="inactive",
            is_confidential=False,
            scopes_requested=["events:write"],
        )
        s.add(client)
        await s.commit()

    async with _client() as http:
        response = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "inactive-client",
                "code": "x",
                "redirect_uri": "https://example.com/cb",
                "code_verifier": "y",
            },
        )
    assert response.status_code == 400
    assert response.json().get("error") == "invalid_client"


# ---------------------------------------------------------------------------
# B. Unsupported grant type
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_token_exchange_unsupported_grant_type():
    """An unrecognised grant_type returns unsupported_grant_type."""
    from portal.database import create_user, get_session
    from portal.models import DeveloperAccount, OAuthClient

    async with get_session() as s:
        user = await create_user(s, email="dev3@example.com", display_name="Dev3")
        dev = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(
            developer_account_id=dev.id,
            client_id="grant-test-client",
            name="Grant Test",
            is_confidential=False,
            scopes_requested=["events:write"],
        )
        s.add(client)
        await s.commit()

    async with _client() as http:
        response = await http.post(
            "/oauth/token",
            data={
                "grant_type": "password",
                "client_id": "grant-test-client",
            },
        )
    assert response.status_code == 400
    assert response.json().get("error") == "unsupported_grant_type"


# ---------------------------------------------------------------------------
# C. Expired authorization code
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_token_exchange_expired_auth_code():
    """An expired authorization code is rejected with invalid_grant."""
    from portal.database import create_event, create_user, get_session
    from portal.models import DeveloperAccount, OAuthAuthorizationCode, OAuthClient

    async with get_session() as s:
        user = await create_user(s, email="exp@example.com", display_name="Exp")
        event = await create_event(s, slug="exp-event", display_name="Exp Event")
        dev = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(
            developer_account_id=dev.id,
            client_id="exp-client",
            name="Exp Client",
            is_confidential=False,
            scopes_requested=["events:write"],
        )
        s.add(client)
        await s.flush()

        raw_code = secrets.token_urlsafe(32)
        verifier, challenge = _pkce_pair()
        s.add(
            OAuthAuthorizationCode(
                client_id=client.id,
                user_id=user.id,
                event_id=event.id,
                scopes=["events:write"],
                code_hash=_hash(raw_code),
                redirect_uri="https://example.com/cb",
                code_challenge=challenge,
                code_challenge_method="S256",
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                used=False,
            )
        )
        await s.commit()
        client_id_str = client.client_id

    async with _client() as http:
        response = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id_str,
                "code": raw_code,
                "redirect_uri": "https://example.com/cb",
                "code_verifier": verifier,
            },
        )
    assert response.status_code == 400
    body = response.json()
    assert body.get("error") == "invalid_grant"
    assert "traceback" not in str(body).lower()


@pytest.mark.anyio
async def test_token_exchange_expired_auth_code_tz_aware():
    """Expiry check works correctly when expires_at is already tz-aware (PostgreSQL behaviour)."""
    from portal.database import create_event, create_user, get_session
    from portal.models import DeveloperAccount, OAuthAuthorizationCode, OAuthClient

    async with get_session() as s:
        user = await create_user(s, email="tzexp@example.com", display_name="TzExp")
        event = await create_event(s, slug="tz-exp-event", display_name="TzExp Event")
        dev = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(
            developer_account_id=dev.id,
            client_id="tz-exp-client",
            name="TzExp Client",
            is_confidential=False,
            scopes_requested=["events:write"],
        )
        s.add(client)
        await s.flush()

        raw_code = secrets.token_urlsafe(32)
        verifier, challenge = _pkce_pair()
        s.add(
            OAuthAuthorizationCode(
                client_id=client.id,
                user_id=user.id,
                event_id=event.id,
                scopes=["events:write"],
                code_hash=_hash(raw_code),
                redirect_uri="https://example.com/cb",
                code_challenge=challenge,
                code_challenge_method="S256",
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                used=False,
            )
        )
        await s.commit()
        client_id_str = client.client_id

    async with _client() as http:
        response = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id_str,
                "code": raw_code,
                "redirect_uri": "https://example.com/cb",
                "code_verifier": verifier,
            },
        )
    assert response.status_code == 400
    assert response.json().get("error") == "invalid_grant"


@pytest.mark.anyio
async def test_token_exchange_wrong_pkce_verifier_issues_no_tokens_or_consumes_code():
    """A PKCE failure rejects the request without consuming either authorization code."""
    exchange = await _seed_authorization_code("pkce-failure-client", with_family=True)
    other = await _seed_authorization_code("pkce-other-client")
    before = await _token_snapshot()
    assert len(before) == 2

    async with _client() as http:
        for invalid in (
            {**exchange, "code_verifier": f"{exchange['code_verifier']}-wrong"},
            {**other, "client_id": exchange["client_id"]},
        ):
            response = await http.post("/oauth/token", data=invalid)
            assert response.status_code == 400
            assert response.json()["error"] == "invalid_grant"
            assert "access_token" not in response.json()
            assert "refresh_token" not in response.json()
            assert await _token_snapshot() == before

        assert (await http.post("/oauth/token", data=other)).status_code == 200
        assert (await http.post("/oauth/token", data=exchange)).status_code == 200


@pytest.mark.anyio
async def test_token_exchange_replayed_authorization_code_issues_no_second_token():
    """Replay leaves the new grant, a rotated family and the other client's code intact."""
    exchange = await _seed_authorization_code("replay-code-client", with_family=True)
    other = await _seed_authorization_code("replay-other-client")

    async with _client() as http:
        first = await http.post("/oauth/token", data=exchange)
        assert first.status_code == 200
        before = await _token_snapshot()
        assert len(before) == 3
        assert before[-1].refresh_token_hash == _hash(first.json()["refresh_token"])
        assert before[-1].revoked is False

        replay = await http.post("/oauth/token", data=exchange)
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"
        assert "access_token" not in replay.json()
        assert "refresh_token" not in replay.json()
        assert await _token_snapshot() == before
        assert (await http.post("/oauth/token", data=other)).status_code == 200


@pytest.mark.anyio
async def test_concurrent_authorization_code_exchange_issues_one_token(tmp_path, monkeypatch):
    """Use separate SQLite connections so the two exchanges have independent transactions."""
    await dispose()
    configure(f"sqlite+aiosqlite:///{tmp_path / 'exchange.db'}")
    await init_db()
    exchange = await _seed_authorization_code("concurrent-code-client")

    # Both requests must observe the unused code before either transaction can claim it.
    claims = asyncio.Barrier(2)
    execute = AsyncSession.execute
    claim_count = 0

    async def synchronize_claim(session, statement, *args, **kwargs):
        nonlocal claim_count
        if isinstance(statement, Update) and statement.table.name == OAuthAuthorizationCode.__tablename__:
            claim_count += 1
            await asyncio.wait_for(claims.wait(), timeout=5)
        return await execute(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", synchronize_claim)

    async with _client() as http:
        responses = await asyncio.gather(
            http.post("/oauth/token", data=exchange),
            http.post("/oauth/token", data=exchange),
        )

    assert claim_count == 2
    success, rejected = sorted(responses, key=lambda response: response.status_code)
    assert success.status_code == 200
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "invalid_grant"
    (token,) = await _token_snapshot()
    assert token.access_token_hash == _hash(success.json()["access_token"])


@pytest.mark.anyio
async def test_oauth_models_is_expired_property():
    """Unit test for is_expired property on OAuthAuthorizationCode and OAuthToken."""
    from portal.models import OAuthAuthorizationCode, OAuthToken

    # 1. OAuthAuthorizationCode with tz-aware datetime
    past_aware = datetime.now(timezone.utc) - timedelta(minutes=10)
    future_aware = datetime.now(timezone.utc) + timedelta(minutes=10)
    code_expired = OAuthAuthorizationCode(expires_at=past_aware)
    code_active = OAuthAuthorizationCode(expires_at=future_aware)
    assert code_expired.is_expired is True
    assert code_active.is_expired is False

    # 2. OAuthAuthorizationCode with naive datetime (SQLite strip simulation)
    past_naive = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10)
    future_naive = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=10)
    code_expired_naive = OAuthAuthorizationCode(expires_at=past_naive)
    code_active_naive = OAuthAuthorizationCode(expires_at=future_naive)
    assert code_expired_naive.is_expired is True
    assert code_active_naive.is_expired is False

    # 3. OAuthToken with tz-aware datetime
    token_expired = OAuthToken(expires_at=past_aware)
    token_active = OAuthToken(expires_at=future_aware)
    assert token_expired.is_expired is True
    assert token_active.is_expired is False

    # 4. OAuthToken with naive datetime
    token_expired_naive = OAuthToken(expires_at=past_naive)
    token_active_naive = OAuthToken(expires_at=future_naive)
    assert token_expired_naive.is_expired is True
    assert token_active_naive.is_expired is False

    # 5. Non-UTC aware datetimes:
    # If buggy code ran .replace(tzinfo=timezone.utc), it would overwrite the offset and flip classification.
    # Past instant with +05:00 offset (clock time is in future relative to UTC):
    tz_east = timezone(timedelta(hours=5))
    past_non_utc = (datetime.now(timezone.utc) - timedelta(minutes=10)).astimezone(tz_east)
    code_non_utc_expired = OAuthAuthorizationCode(expires_at=past_non_utc)
    token_non_utc_expired = OAuthToken(expires_at=past_non_utc)
    assert code_non_utc_expired.is_expired is True
    assert token_non_utc_expired.is_expired is True

    # Future instant with -05:00 offset (clock time is in past relative to UTC):
    tz_west = timezone(timedelta(hours=-5))
    future_non_utc = (datetime.now(timezone.utc) + timedelta(minutes=10)).astimezone(tz_west)
    code_non_utc_active = OAuthAuthorizationCode(expires_at=future_non_utc)
    token_non_utc_active = OAuthToken(expires_at=future_non_utc)
    assert code_non_utc_active.is_expired is False
    assert token_non_utc_active.is_expired is False


@pytest.mark.anyio
async def test_require_oauth_scope_expired_token():
    """require_oauth_scope rejects expired tokens at boundary using oauth_token.is_expired."""
    from unittest.mock import MagicMock

    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials

    from portal.auth import require_oauth_scope
    from portal.database import create_event, create_user, get_session
    from portal.models import DeveloperAccount, OAuthClient, OAuthToken

    async with get_session() as s:
        user = await create_user(s, email="auth_exp@example.com", display_name="AuthExp")
        event = await create_event(s, slug="authexp-event", display_name="AuthExp Event")
        dev = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(
            developer_account_id=dev.id,
            client_id="authexp-client",
            name="AuthExp Client",
            status="active",
            is_confidential=False,
            scopes_requested=["events:read"],
        )
        s.add(client)
        await s.flush()

        raw_tok = secrets.token_urlsafe(32)
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        tok = OAuthToken(
            client_id=client.id,
            user_id=user.id,
            event_id=event.id,
            scopes=["events:read"],
            access_token_hash=_hash(raw_tok),
            expires_at=past,
        )
        s.add(tok)
        await s.commit()

    async with get_session() as s:
        req = MagicMock()
        dep = require_oauth_scope("events:read")
        cred = HTTPAuthorizationCredentials(scheme="Bearer", credentials=raw_tok)
        with pytest.raises(HTTPException) as exc_info:
            await dep(request=req, db=s, token=cred)
        assert exc_info.value.status_code == 401
        assert exc_info.value.detail == "Token expired"


# ---------------------------------------------------------------------------
# D. Successful authorization-code exchange
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_token_exchange_success_authorization_code():
    """
    A valid authorization-code exchange:
    - returns access_token, refresh_token, token_type=Bearer, expires_in=3600
    - scope matches what was stored on the auth code
    - OAuthToken record is created and not revoked
    - Authorization code is marked used
    - OAuthAuditLog record with action=token_exchange_code is created
    """
    from sqlalchemy import select

    from portal.database import create_event, create_user, get_session
    from portal.models import (
        DeveloperAccount,
        OAuthAuditLog,
        OAuthAuthorizationCode,
        OAuthClient,
        OAuthToken,
    )

    async with get_session() as s:
        user = await create_user(s, email="success@example.com", display_name="Success")
        event = await create_event(s, slug="success-event", display_name="Success Event")
        dev = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(
            developer_account_id=dev.id,
            client_id="success-client",
            name="Success Client",
            is_confidential=False,
            scopes_requested=["events:write", "events:read"],
        )
        s.add(client)
        await s.flush()

        raw_code = secrets.token_urlsafe(32)
        verifier, challenge = _pkce_pair()
        code_scopes = ["events:write"]
        s.add(
            OAuthAuthorizationCode(
                client_id=client.id,
                user_id=user.id,
                event_id=event.id,
                scopes=code_scopes,
                code_hash=_hash(raw_code),
                redirect_uri="https://example.com/cb",
                code_challenge=challenge,
                code_challenge_method="S256",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                used=False,
            )
        )
        await s.commit()
        client_id_str = client.client_id
        client_db_id = client.id
        user_id = user.id
        event_id = event.id

    async with _client() as http:
        response = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id_str,
                "code": raw_code,
                "redirect_uri": "https://example.com/cb",
                "code_verifier": verifier,
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()

    assert "access_token" in body
    assert "refresh_token" in body
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 3600
    assert set(body["scope"].split(" ")) == set(code_scopes)

    async with get_session() as s:
        code_res = await s.execute(
            select(OAuthAuthorizationCode).where(OAuthAuthorizationCode.code_hash == _hash(raw_code))
        )
        auth_code = code_res.scalars().first()
        assert auth_code is not None
        assert auth_code.used is True

        token_res = await s.execute(
            select(OAuthToken).where(OAuthToken.access_token_hash == _hash(body["access_token"]))
        )
        token = token_res.scalars().first()
        assert token is not None
        assert token.revoked is False
        assert token.client_id == client_db_id
        assert token.user_id == user_id
        assert token.event_id == event_id
        assert set(token.scopes) == set(code_scopes)

        audit_res = await s.execute(
            select(OAuthAuditLog).where(
                OAuthAuditLog.token_id == token.id,
                OAuthAuditLog.action == "token_exchange_code",
            )
        )
        audit = audit_res.scalars().first()
        assert audit is not None
        assert audit.status_code == 200


# ---------------------------------------------------------------------------
# E. Refresh-token family isolation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_refresh_token_reuse_only_revokes_compromised_family():
    """
    Two independent refresh-token families share the same client/user/event.

    Family A: A1 -> A2 (already revoked) -> A3 (current)
    Family B: B1 -> B2 (current)

    Replaying A2's refresh token triggers reuse detection.
    Only Family A must be revoked; Family B must remain valid.
    """
    from sqlalchemy import select

    from portal.database import create_event, create_user, get_session
    from portal.models import DeveloperAccount, OAuthClient, OAuthToken

    async with get_session() as s:
        user = await create_user(s, email="family@example.com", display_name="Family")
        event = await create_event(s, slug="family-event", display_name="Family Event")
        dev = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(
            developer_account_id=dev.id,
            client_id="family-client",
            name="Family Client",
            is_confidential=False,
            scopes_requested=["events:write"],
        )
        s.add(client)
        await s.flush()

        def _make_token(parent_id=None, revoked=False):
            raw_access = secrets.token_urlsafe(32)
            raw_refresh = secrets.token_urlsafe(32)
            tok = OAuthToken(
                client_id=client.id,
                user_id=user.id,
                event_id=event.id,
                scopes=["events:write"],
                access_token_hash=_hash(raw_access),
                refresh_token_hash=_hash(raw_refresh),
                parent_token_id=parent_id,
                revoked=revoked,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            return tok, raw_refresh

        # Family A: A1 -> A2 (revoked) -> A3
        A1, _ = _make_token()
        s.add(A1)
        await s.flush()
        A2, _ = _make_token(parent_id=A1.id, revoked=True)
        s.add(A2)
        await s.flush()
        A3, _ = _make_token(parent_id=A2.id)
        s.add(A3)
        await s.flush()

        # Store a known refresh token on A2 so we can replay it
        a2_raw_refresh = secrets.token_urlsafe(32)
        A2.refresh_token_hash = _hash(a2_raw_refresh)

        # Family B: B1 -> B2
        B1, _ = _make_token()
        s.add(B1)
        await s.flush()
        B2, _ = _make_token(parent_id=B1.id)
        s.add(B2)
        await s.flush()

        client_id_str = client.client_id
        a1_id, a2_id, a3_id = A1.id, A2.id, A3.id
        b1_id, b2_id = B1.id, B2.id
        await s.commit()

    # Replay A2's refresh token (already revoked — this triggers reuse detection)
    async with _client() as http:
        response = await http.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id_str,
                "refresh_token": a2_raw_refresh,
            },
        )

    assert response.status_code == 400
    body = response.json()
    assert body.get("error") == "invalid_grant"
    assert "reuse" in body.get("error_description", "").lower()

    async with get_session() as s:
        a1 = await s.get(OAuthToken, a1_id)
        a2 = await s.get(OAuthToken, a2_id)
        a3 = await s.get(OAuthToken, a3_id)
        b1 = await s.get(OAuthToken, b1_id)
        b2 = await s.get(OAuthToken, b2_id)

        # Entire Family A revoked
        assert a1.revoked is True, "A1 (root) must be revoked"
        assert a2.revoked is True, "A2 was already revoked"
        assert a3.revoked is True, "A3 (live token) must be revoked"

        # Family B untouched
        assert b1.revoked is False, "B1 must NOT be revoked"
        assert b2.revoked is False, "B2 must NOT be revoked"


# ---------------------------------------------------------------------------
# F. Rollback: partial failure after code claim
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_token_exchange_rollback_on_failure():
    """
    If token creation raises after the authorization code is atomically claimed,
    the transaction rolls back and the code is not permanently locked out.
    """
    from unittest.mock import patch

    from sqlalchemy import select

    from portal.database import create_event, create_user, get_session
    from portal.models import (
        DeveloperAccount,
        OAuthAuditLog,
        OAuthAuthorizationCode,
        OAuthClient,
        OAuthToken,
    )

    async with get_session() as s:
        user = await create_user(s, email="rollback@example.com", display_name="Rollback")
        event = await create_event(s, slug="rollback-event", display_name="Rollback Event")
        dev = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(
            developer_account_id=dev.id,
            client_id="rollback-client",
            name="Rollback Client",
            is_confidential=False,
            scopes_requested=["events:write"],
        )
        s.add(client)
        await s.flush()

        raw_code = secrets.token_urlsafe(32)
        verifier, challenge = _pkce_pair()
        s.add(
            OAuthAuthorizationCode(
                client_id=client.id,
                user_id=user.id,
                event_id=event.id,
                scopes=["events:write"],
                code_hash=_hash(raw_code),
                redirect_uri="https://example.com/cb",
                code_challenge=challenge,
                code_challenge_method="S256",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                used=False,
            )
        )
        await s.commit()
        client_id_str = client.client_id
        client_db_id = client.id

    # Patch OAuthToken.__init__ to raise, simulating a crash during token creation
    def broken_init(self, *args, **kwargs):
        raise RuntimeError("Simulated DB failure during token creation")

    with patch.object(OAuthToken, "__init__", broken_init):
        from httpx import ASGITransport, AsyncClient

        from fastapi_app import app

        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as http:
            response = await http.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id_str,
                    "code": raw_code,
                    "redirect_uri": "https://example.com/cb",
                    "code_verifier": verifier,
                },
            )

    # Endpoint must not return 200
    assert response.status_code in (400, 500)

    # The rolled-back transaction must not have permanently consumed the code
    async with get_session() as s:
        code_res = await s.execute(
            select(OAuthAuthorizationCode).where(OAuthAuthorizationCode.code_hash == _hash(raw_code))
        )
        auth_code = code_res.scalars().first()
        assert auth_code is not None
        assert auth_code.used is False, (
            "Authorization code must not be permanently marked used after a rolled-back transaction"
        )

        # No orphaned OAuthToken records
        token_res = await s.execute(
            select(OAuthToken).where(OAuthToken.client_id == client_db_id)
        )
        assert token_res.scalars().first() is None, "No orphaned token records should exist"

        # No orphaned OAuthAuditLog records from the failed transaction
        audit_res = await s.execute(
            select(OAuthAuditLog).where(OAuthAuditLog.client_id == client_db_id)
        )
        assert audit_res.scalars().first() is None, "No orphaned audit log records should exist"
