from __future__ import annotations

import os
from datetime import datetime, timezone
from html import unescape
from urllib.parse import parse_qs, urlsplit

os.environ["BOOTH_ACCESS_TOKEN"] = ""

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi_app import app
from portal.auth import create_user_token
from portal.config import settings
from portal.database import get_session
from portal.models import (
    DeveloperAccount,
    Event,
    EventMembership,
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthToken,
    User,
)
from portal.rate_limit import InMemoryRateLimiter
from portal.roles import ROOM_COORDINATOR
from portal.routers.oauth import hash_token, is_trusted_client


@pytest.fixture(autouse=True)
async def setup_db():
    from portal.database import configure, dispose, init_db

    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture(autouse=True)
def trust_confidential_client(monkeypatch):
    """The confidential client here plays Eventyay, which the operator trusts (#925)."""
    monkeypatch.setattr(settings, "oauth_trusted_client_ids", "test_confidential_client")
    monkeypatch.setattr("portal.routers.oauth.auth_rate_limiter", InMemoryRateLimiter(10, 60))


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def setup_oauth_clients(setup_db):
    from portal.database import get_session

    async with get_session() as session:
        # Add a user (authorized organizer)
        user = User(email="test@example.com", display_name="Test User")
        session.add(user)

        # Add an unrelated user
        unrelated_user = User(email="unrelated@example.com", display_name="Unrelated User")
        session.add(unrelated_user)
        await session.flush()

        # Add a developer account
        from portal.models import DeveloperAccount

        developer = DeveloperAccount(user_id=user.id)
        session.add(developer)
        await session.flush()

        # 1. Create a public client
        public_client = OAuthClient(
            developer_account_id=developer.id,
            client_id="test_public_client",
            name="Test Public Client",
            is_confidential=False,
            redirect_uris=["http://localhost/callback"],
            scopes_requested=["events:write", "events:read"],
        )
        from portal.routers.oauth import hash_token

        # 2. Create a confidential client
        confidential_client = OAuthClient(
            developer_account_id=developer.id,
            client_id="test_confidential_client",
            client_secret_hash=hash_token("test_secret"),
            name="Test Confidential Client",
            is_confidential=True,
            redirect_uris=["http://localhost/callback"],
            scopes_requested=["events:write", "events:read"],
        )
        session.add(public_client)
        session.add(confidential_client)

        # Add an event that has an owner
        event = Event(slug="owned-event", display_name="Owned Event")
        session.add(event)

        # Add a truly ownerless event
        ownerless_event = Event(slug="truly-ownerless-event", display_name="Ownerless Event")
        session.add(ownerless_event)
        await session.flush()

        # Assign user as event owner for the first event
        membership = EventMembership(user_id=user.id, event_id=event.id, role="event_owner")
        session.add(membership)

        await session.flush()
        session.expunge_all()
        await session.commit()

    return {
        "public_client": public_client,
        "confidential_client": confidential_client,
        "event": event,
        "ownerless_event": ownerless_event,
        "user": user,
        "unrelated_user": unrelated_user,
    }


class TestOAuthMultiOrganizer:
    @pytest.mark.anyio
    async def test_oauth_confidential_client_authorized_organizer(self, setup_oauth_clients):
        """
        confidential client + authorized organizer -> success
        """
        client = setup_oauth_clients["confidential_client"]
        event = setup_oauth_clients["event"]

        from portal.auth import create_user_token

        user_token = create_user_token(user_id=setup_oauth_clients["user"].id, email="test@example.com")

        async with _client() as c:
            response = await c.post(
                "/oauth/authorize",
                data={
                    "client_id": client.client_id,
                    "redirect_uri": "http://localhost/callback",
                    "response_type": "code",
                    "code_challenge": "challenge",
                    "code_challenge_method": "S256",
                    "state": "state123",
                    "event_id": str(event.id),
                    "scope": "events:write events:read",
                    "action": "allow",
                },
                cookies={"user_token": user_token},
            )

        assert response.status_code == 303, f"Expected 303, got {response.status_code}: {response.json()}"
        assert "code=" in response.headers.get("location", "")

    @pytest.mark.anyio
    async def test_oauth_confidential_client_unrelated_user(self, setup_oauth_clients):
        """
        confidential client + unrelated VoxBento user -> denied
        """
        client = setup_oauth_clients["confidential_client"]
        event = setup_oauth_clients["event"]

        from portal.auth import create_user_token

        user_token = create_user_token(user_id=setup_oauth_clients["unrelated_user"].id, email="unrelated@example.com")

        async with _client() as c:
            response = await c.post(
                "/oauth/authorize",
                data={
                    "client_id": client.client_id,
                    "redirect_uri": "http://localhost/callback",
                    "response_type": "code",
                    "code_challenge": "challenge",
                    "code_challenge_method": "S256",
                    "state": "state123",
                    "event_id": str(event.id),
                    "scope": "events:write events:read",
                    "action": "allow",
                },
                cookies={"user_token": user_token},
            )

        # The client is listed in OAUTH_TRUSTED_CLIENT_IDS, so it handles multi-organizer auth
        assert response.status_code == 303, f"Expected 303, got {response.status_code}: {response.json()}"
        assert "code=" in response.headers.get("location", "")

    @pytest.mark.anyio
    async def test_oauth_confidential_client_trust(self, setup_oauth_clients):
        """
        confidential client + ownerless event -> success (trusted auto-provisioning)
        """
        client = setup_oauth_clients["confidential_client"]
        event = setup_oauth_clients["ownerless_event"]

        from portal.auth import create_user_token

        user_token = create_user_token(user_id=setup_oauth_clients["user"].id, email="test@example.com")

        async with _client() as c:
            response = await c.post(
                "/oauth/authorize",
                data={
                    "client_id": client.client_id,
                    "redirect_uri": "http://localhost/callback",
                    "response_type": "code",
                    "code_challenge": "challenge",
                    "code_challenge_method": "S256",
                    "state": "state123",
                    "event_id": str(event.id),
                    "scope": "events:write events:read",
                    "action": "allow",
                },
                cookies={"user_token": user_token},
            )

        assert response.status_code == 303, f"Expected 303, got {response.status_code}: {response.json()}"
        assert "code=" in response.headers.get("location", "")

    @pytest.mark.anyio
    async def test_oauth_public_client_rejection(self, setup_oauth_clients):
        """
        public client + unrelated user -> denied
        """
        client = setup_oauth_clients["public_client"]
        event = setup_oauth_clients["event"]

        from portal.auth import create_user_token

        user_token = create_user_token(user_id=setup_oauth_clients["unrelated_user"].id, email="unrelated@example.com")

        async with _client() as c:
            response = await c.post(
                "/oauth/authorize",
                data={
                    "client_id": client.client_id,
                    "redirect_uri": "http://localhost/callback",
                    "response_type": "code",
                    "code_challenge": "challenge",
                    "code_challenge_method": "S256",
                    "state": "state123",
                    "event_id": str(event.id),
                    "scope": "events:write events:read",
                    "action": "allow",
                },
                cookies={"user_token": user_token},
            )

        assert response.status_code == 403

    @pytest.mark.anyio
    async def test_oauth_confidential_client_unregistered_scopes(self, setup_oauth_clients):
        """
        confidential client cannot request unregistered scopes
        (i.e., requesting rooms:read when only events:write and events:read are registered should result in 403 since it strips to empty or misses required scope)
        """
        client = setup_oauth_clients["confidential_client"]
        event = setup_oauth_clients["event"]

        from portal.auth import create_user_token

        user_token = create_user_token(user_id=setup_oauth_clients["user"].id, email="test@example.com")

        async with _client() as c:
            response = await c.post(
                "/oauth/authorize",
                data={
                    "client_id": client.client_id,
                    "redirect_uri": "http://localhost/callback",
                    "response_type": "code",
                    "code_challenge": "challenge",
                    "code_challenge_method": "S256",
                    "state": "state123",
                    "event_id": str(event.id),
                    "scope": "rooms:read",
                    "action": "allow",
                },
                cookies={"user_token": user_token},
            )

        # Because rooms:read is not in client.scopes_requested, effective_scopes is empty -> 403
        assert response.status_code == 403

    @pytest.mark.anyio
    async def test_token_reuse_wrong_organizer(self, setup_oauth_clients):
        """
        Test that using a token from Event A on Event B returns a 404 (preventing existence leaks).
        """
        from portal.database import get_session
        from portal.routers.oauth import hash_token

        async with get_session() as session:
            # Create a second event
            event_b = Event(slug="event-b", display_name="Event B")
            session.add(event_b)
            await session.flush()

            event_a = setup_oauth_clients["event"]
            client = setup_oauth_clients["confidential_client"]
            user = setup_oauth_clients["user"]

            from datetime import datetime, timedelta, timezone

            token_record = OAuthToken(
                client_id=client.id,
                user_id=user.id,
                event_id=event_a.id,
                scopes=["events:read"],
                access_token_hash=hash_token("test_access_token_a"),
                refresh_token_hash=hash_token("test_refresh_token_a"),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            session.add(token_record)
            await session.flush()
            session.expunge_all()
            await session.commit()

        headers = {"Authorization": "Bearer test_access_token_a"}
        async with _client() as c:
            response = await c.get(f"/api/v1/events/{event_b.slug}", headers=headers)

        assert response.status_code == 404

    @pytest.mark.anyio
    async def test_suspended_client_token(self, setup_oauth_clients):
        """
        suspended/revoked confidential client cannot use previously issued tokens
        """
        from portal.database import get_session
        from portal.routers.oauth import hash_token

        async with get_session() as session:
            client = setup_oauth_clients["confidential_client"]

            # Suspend the client
            from sqlalchemy import select

            db_client = (
                (await session.execute(select(OAuthClient).where(OAuthClient.id == client.id))).scalars().first()
            )
            db_client.status = "suspended"

            event_a = setup_oauth_clients["event"]
            user = setup_oauth_clients["user"]

            from datetime import datetime, timedelta, timezone

            token_record = OAuthToken(
                client_id=client.id,
                user_id=user.id,
                event_id=event_a.id,
                scopes=["events:read"],
                access_token_hash=hash_token("test_access_token_suspended"),
                refresh_token_hash=hash_token("test_refresh_token_suspended"),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            session.add(token_record)
            await session.flush()
            session.expunge_all()
            await session.commit()

        headers = {"Authorization": "Bearer test_access_token_suspended"}
        async with _client() as c:
            response = await c.get(f"/api/v1/events/{event_a.slug}", headers=headers)

        assert response.status_code == 401
        assert response.json()["detail"] == "Client is not active"

    @pytest.mark.anyio
    async def test_authorization_code_replay(self, setup_oauth_clients):
        """
        authorization-code replay/concurrent exchange -> exactly one success
        """
        client = setup_oauth_clients["confidential_client"]
        event = setup_oauth_clients["event"]
        user = setup_oauth_clients["user"]

        import secrets

        from portal.database import get_session
        from portal.routers.oauth import hash_token

        code = secrets.token_urlsafe(32)
        code_hash = hash_token(code)

        import base64
        import hashlib

        verifier = "my-secure-verifier-my-secure-verifier"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")

        async with get_session() as session:
            from datetime import datetime, timedelta, timezone

            auth_code = OAuthAuthorizationCode(
                client_id=client.id,
                user_id=user.id,
                event_id=event.id,
                code_hash=code_hash,
                scopes=["events:read"],
                redirect_uri="http://localhost/callback",
                code_challenge=challenge,
                code_challenge_method="S256",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
            session.add(auth_code)
            await session.flush()
            session.expunge_all()
            await session.commit()

        # Exchange the code twice
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "http://localhost/callback",
            "client_id": client.client_id,
            "client_secret": "test_secret",
            "code_verifier": verifier,
            "event": event.slug,
        }

        async with _client() as c:
            # First exchange
            response1 = await c.post("/oauth/token", data=data)
            assert response1.status_code == 200

            # Second exchange (replay)
            response2 = await c.post("/oauth/token", data=data)
            assert response2.status_code == 400
            assert response2.json()["error"] == "invalid_grant"

    @pytest.mark.anyio
    async def test_unrelated_token_cannot_claim_ownerless_event(self, setup_oauth_clients):
        """
        Ensure a token scoped to Event A cannot claim ownership of an ownerless Event B.
        """
        from datetime import datetime, timedelta, timezone

        from portal.database import get_session
        from portal.routers.oauth import hash_token

        async with get_session() as session:
            # Create an ownerless event
            event_b = Event(slug="ownerless-event", display_name="Ownerless Event")
            session.add(event_b)
            await session.flush()

            event_a = setup_oauth_clients["event"]
            client = setup_oauth_clients["confidential_client"]
            user = setup_oauth_clients["user"]

            token_record = OAuthToken(
                client_id=client.id,
                user_id=user.id,
                event_id=event_a.id,
                scopes=["events:write"],
                access_token_hash=hash_token("test_access_token_events_write"),
                refresh_token_hash=hash_token("test_refresh_token_events_write"),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            session.add(token_record)
            await session.flush()
            session.expunge_all()
            await session.commit()

        headers = {"Authorization": "Bearer test_access_token_events_write"}
        async with _client() as c:
            response = await c.post(
                "/api/v1/events/",
                headers=headers,
                json={
                    "slug": "ownerless-event",
                    "name": "Hijacked Event",
                    "organizer_emails": ["attacker@example.com"],
                },
            )

        assert response.status_code == 403
        assert "Not authorized to manage memberships" in response.json()["detail"]

    @pytest.mark.anyio
    async def test_admin_redirect_room_disambiguation(self, setup_oauth_clients):
        """
        Verify that room lookup by-slug resolves numeric room ID collisions properly.
        """
        from portal.database import get_session
        from portal.models import Room

        event = setup_oauth_clients["event"]
        async with get_session() as session:
            # Create Room A with id=10, eventyay_room_id="20"
            room_a = Room(id=10, event_id=event.id, display_name="Room A", eventyay_room_id="20")
            # Create Room B with id=20, eventyay_room_id="10"
            room_b = Room(id=20, event_id=event.id, display_name="Room B", eventyay_room_id="10")
            session.add(room_a)
            session.add(room_b)
            await session.flush()
            session.expunge_all()
            await session.commit()

        owner = setup_oauth_clients["user"]
        async with _client() as c:
            c.cookies.set("user_token", create_user_token(user_id=owner.id, email=owner.email))
            # 1. Unambiguous by-eventyay URL for eventyay_room_id="10" (which is Room B)
            res1 = await c.get(f"/workspace/events/by-slug/{event.slug}/rooms/by-eventyay/10")
            assert res1.status_code == 303
            assert f"/workspace/events/{event.id}/rooms/20/" in res1.headers["location"]

            # 2. Query param ?by=eventyay for eventyay_room_id="10" (Room B)
            res2 = await c.get(f"/workspace/events/by-slug/{event.slug}/rooms/10?by=eventyay")
            assert res2.status_code == 303
            assert f"/workspace/events/{event.id}/rooms/20/" in res2.headers["location"]

            # 3. Query param ?by=id for internal id=10 (Room A)
            res3 = await c.get(f"/workspace/events/by-slug/{event.slug}/rooms/10?by=id")
            assert res3.status_code == 303
            assert f"/workspace/events/{event.id}/rooms/10/" in res3.headers["location"]


# ── Clicking Allow gives no role; the token exchange does (fix for #740) ──


def _allow_form(client, event_id, challenge="challenge"):
    return {
        "client_id": client.client_id,
        "redirect_uri": "http://localhost/callback",
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "state123",
        "event_id": str(event_id),
        "scope": "events:write events:read",
        "action": "allow",
    }


async def _role(user_id, event_id):
    from sqlalchemy import select

    from portal.database import get_session

    async with get_session() as session:
        membership = await session.scalar(
            select(EventMembership).where(EventMembership.user_id == user_id, EventMembership.event_id == event_id)
        )
        return membership.role if membership else None


@pytest.mark.anyio
@pytest.mark.parametrize("event_key", ["event", "ownerless_event"])
async def test_allow_alone_does_not_make_anyone_event_owner(setup_oauth_clients, event_key):
    """A signed-in stranger who opens the Allow page for someone else's event gains nothing."""
    from portal.auth import create_user_token

    stranger = setup_oauth_clients["unrelated_user"]
    event = setup_oauth_clients[event_key]
    cookies = {"user_token": create_user_token(user_id=stranger.id, email=stranger.email)}
    async with _client() as c:
        for key in ("confidential_client", "public_client"):
            await c.post("/oauth/authorize", data=_allow_form(setup_oauth_clients[key], event.id), cookies=cookies)
    assert await _role(stranger.id, event.id) is None


@pytest.mark.anyio
async def test_allow_alone_does_not_upgrade_an_existing_role(setup_oauth_clients):
    from portal.auth import create_user_token
    from portal.database import get_session

    stranger = setup_oauth_clients["unrelated_user"]
    event = setup_oauth_clients["event"]
    async with get_session() as session:
        session.add(EventMembership(user_id=stranger.id, event_id=event.id, role="interpreter"))
    cookies = {"user_token": create_user_token(user_id=stranger.id, email=stranger.email)}
    async with _client() as c:
        res = await c.post(
            "/oauth/authorize", data=_allow_form(setup_oauth_clients["confidential_client"], event.id), cookies=cookies
        )
    assert res.status_code == 303
    assert await _role(stranger.id, event.id) == "interpreter"


@pytest.mark.anyio
async def test_token_exchange_with_the_client_secret_makes_the_organizer_owner(setup_oauth_clients):
    """The normal Eventyay flow still works: the server-side exchange gives ownership."""
    import base64
    import hashlib
    import urllib.parse

    from portal.auth import create_user_token

    organizer = setup_oauth_clients["unrelated_user"]
    event = setup_oauth_clients["ownerless_event"]
    client = setup_oauth_clients["confidential_client"]
    verifier = "organizer-verifier-organizer-verifier-0123"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    cookies = {"user_token": create_user_token(user_id=organizer.id, email=organizer.email)}
    async with _client() as c:
        allow = await c.post("/oauth/authorize", data=_allow_form(client, event.id, challenge), cookies=cookies)
        code = urllib.parse.parse_qs(urllib.parse.urlparse(allow.headers["location"]).query)["code"][0]
        assert await _role(organizer.id, event.id) is None

        token_data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "http://localhost/callback",
            "client_id": client.client_id,
            "code_verifier": verifier,
            "event": event.slug,
        }
        wrong_secret = await c.post("/oauth/token", data={**token_data, "client_secret": "wrong"})
        assert wrong_secret.status_code == 401
        assert await _role(organizer.id, event.id) is None

        ok = await c.post("/oauth/token", data={**token_data, "client_secret": "test_secret"})
    assert ok.status_code == 200
    assert await _role(organizer.id, event.id) == "event_owner"


# ── The client can bind the code to the event it started the flow for (#925) ──


async def _code_for(c, client, user, event_id, form=None):
    import base64
    import hashlib
    import urllib.parse

    from portal.auth import create_user_token

    verifier = "event-binding-verifier-event-binding-0123"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    cookies = {"user_token": create_user_token(user_id=user.id, email=user.email)}
    data = {**(form or _allow_form(client, event_id)), "code_challenge": challenge}
    allow = await c.post("/oauth/authorize", data=data, cookies=cookies)
    code = urllib.parse.parse_qs(urllib.parse.urlparse(allow.headers["location"]).query)["code"][0]
    return {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://localhost/callback",
        "client_id": client.client_id,
        "client_secret": "test_secret",
        "code_verifier": verifier,
    }


@pytest.mark.anyio
async def test_token_exchange_rejects_a_code_for_another_event(setup_oauth_clients):
    """Eventyay started the flow for the attacker's event; the browser swapped in the victim's."""
    attacker = setup_oauth_clients["unrelated_user"]
    own_event = setup_oauth_clients["event"]
    victim_event = setup_oauth_clients["ownerless_event"]
    client = setup_oauth_clients["confidential_client"]
    async with _client() as c:
        token_data = await _code_for(c, client, attacker, victim_event.id)
        res = await c.post("/oauth/token", data={**token_data, "event": own_event.slug})
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_grant"
    assert await _role(attacker.id, victim_event.id) is None


@pytest.mark.anyio
async def test_token_exchange_with_the_matching_event_returns_it(setup_oauth_clients):
    organizer = setup_oauth_clients["unrelated_user"]
    event = setup_oauth_clients["ownerless_event"]
    client = setup_oauth_clients["confidential_client"]
    async with _client() as c:
        token_data = await _code_for(c, client, organizer, event.id)
        res = await c.post("/oauth/token", data={**token_data, "event": event.slug})
        assert res.status_code == 200
        assert res.json()["event"] == event.slug
        refreshed = await c.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": res.json()["refresh_token"],
                "client_id": client.client_id,
                "client_secret": "test_secret",
            },
        )
    assert refreshed.status_code == 200
    assert refreshed.json()["event"] == event.slug
    assert await _role(organizer.id, event.id) == "event_owner"


@pytest.mark.anyio
async def test_trusted_client_must_name_the_event(setup_oauth_clients):
    """The issue as filed: the browser swapped in the victim's event and the client sent none."""
    attacker = setup_oauth_clients["unrelated_user"]
    victim_event = setup_oauth_clients["event"]
    client = setup_oauth_clients["confidential_client"]
    async with _client() as c:
        token_data = await _code_for(c, client, attacker, victim_event.id)
        res = await c.post("/oauth/token", data=token_data)
        assert res.status_code == 400
        assert res.json() == {"error": "invalid_request", "error_description": "Missing 'event' parameter"}
    assert await _role(attacker.id, victim_event.id) is None
    async with get_session() as session:
        code = await session.scalar(
            select(OAuthAuthorizationCode).where(OAuthAuthorizationCode.code_hash == hash_token(token_data["code"]))
        )
    assert code.used is False


@pytest.mark.anyio
async def test_user_deactivated_before_the_exchange_gets_nothing(setup_oauth_clients):
    """An Admin deactivates the organizer between Allow and the token exchange."""
    organizer = setup_oauth_clients["unrelated_user"]
    event = setup_oauth_clients["ownerless_event"]
    client = setup_oauth_clients["confidential_client"]
    async with _client() as c:
        token_data = await _code_for(c, client, organizer, event.id)
        async with get_session() as session:
            (await session.get(User, organizer.id)).is_active = False
        res = await c.post("/oauth/token", data={**token_data, "event": event.slug})
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_grant"
    assert await _role(organizer.id, event.id) is None


# ── Only clients in OAUTH_TRUSTED_CLIENT_IDS vouch for organizers (#925) ──


@pytest.fixture
async def developer_app(setup_oauth_clients):
    """A confidential client any approved developer can register, not listed as trusted."""
    async with get_session() as session:
        developer = DeveloperAccount(user_id=setup_oauth_clients["unrelated_user"].id, status="approved")
        session.add(developer)
        await session.flush()
        app_client = OAuthClient(
            developer_account_id=developer.id,
            client_id="developer_app",
            client_secret_hash=hash_token("test_secret"),
            name="Developer App",
            is_confidential=True,
            redirect_uris=["http://localhost/callback"],
            scopes_requested=["events:write", "events:read"],
        )
        session.add(app_client)
        await session.flush()
        session.expunge_all()
    return app_client


@pytest.mark.anyio
@pytest.mark.parametrize("event_key", ["event", "ownerless_event"])
async def test_developer_app_cannot_name_someone_elses_event(setup_oauth_clients, developer_app, event_key):
    """The developer authorizes their own confidential app for an event they do not own."""
    attacker = setup_oauth_clients["unrelated_user"]
    event = setup_oauth_clients[event_key]
    cookies = {"user_token": create_user_token(user_id=attacker.id, email=attacker.email)}
    async with _client() as c:
        page = await c.get(
            "/oauth/authorize",
            params={
                "client_id": developer_app.client_id,
                "redirect_uri": "http://localhost/callback",
                "response_type": "code",
                "scope": "events:write events:read",
                "state": "state123",
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
                "event": event.slug,
            },
            cookies=cookies,
        )
        allow = await c.post("/oauth/authorize", data=_allow_form(developer_app, event.id), cookies=cookies)
    assert page.status_code == 403
    assert allow.status_code == 403
    assert await _role(attacker.id, event.id) is None


def authorization_query(client, slug):
    return {
        "client_id": client.client_id,
        "redirect_uri": client.redirect_uris[0],
        "response_type": "code",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
        "scope": "events:write events:read",
        "event": slug,
        "state": "attempt+one&two",
        "login_hint": "owner+demo@example.org",
    }


@pytest.mark.anyio
async def test_deleted_event_cannot_reopen_consent_or_finish_an_old_request(setup_oauth_clients):
    client = setup_oauth_clients["confidential_client"]
    organizer = setup_oauth_clients["unrelated_user"]
    event = setup_oauth_clients["ownerless_event"]
    async with _client() as c:
        code = await _code_for(c, client, organizer, event.id)
        async with get_session() as db:
            (await db.get(Event, event.id)).deleted_at = datetime.now(timezone.utc)

        c.cookies.set("user_token", create_user_token(user_id=organizer.id, email=organizer.email))
        page = await c.get(
            "/oauth/authorize", params=authorization_query(client, event.slug), headers={"Accept": "text/html"}
        )
        allow = await c.post("/oauth/authorize", data=_allow_form(client, event.id))
        token = await c.post("/oauth/token", data={**code, "event": event.slug})
    assert page.status_code == 404
    assert page.headers["cache-control"] == "no-store"
    assert "no longer available" in page.text and 'name="event_id"' not in page.text
    assert allow.status_code == 404
    assert token.status_code == 400 and token.json()["error"] == "invalid_grant"
    assert await _role(organizer.id, event.id) is None


@pytest.mark.anyio
@pytest.mark.parametrize("during_refresh", [False, True])
async def test_deleted_event_cannot_refresh_a_previous_connection(setup_oauth_clients, monkeypatch, during_refresh):
    client = setup_oauth_clients["confidential_client"]
    organizer = setup_oauth_clients["user"]
    event = setup_oauth_clients["event"]
    async with _client() as c:
        code = await _code_for(c, client, organizer, event.id)
        token = await c.post("/oauth/token", data={**code, "event": event.slug})
        assert token.status_code == 200
        if during_refresh:
            # Simulate deletion winning before the first SQLite write in the refresh request.
            execute = AsyncSession.execute
            deleted = False

            async def before_write(db, statement, *args, **kwargs):
                nonlocal deleted
                if not deleted and getattr(statement, "is_update", False):
                    deleted = True
                    async with get_session() as other:
                        (await other.get(Event, event.id)).deleted_at = datetime.now(timezone.utc)
                return await execute(db, statement, *args, **kwargs)

            monkeypatch.setattr(AsyncSession, "execute", before_write)
        else:
            async with get_session() as db:
                (await db.get(Event, event.id)).deleted_at = datetime.now(timezone.utc)
        response = await c.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": token.json()["refresh_token"],
                "client_id": client.client_id,
                "client_secret": "test_secret",
            },
        )
    assert response.status_code == 400 and response.json()["error"] == "invalid_grant"


@pytest.mark.anyio
@pytest.mark.parametrize("slug", ["owned-event", "new-event", "deleted-event"])
async def test_browser_denial_offers_account_switch_without_disclosing_the_event(
    setup_oauth_clients, developer_app, slug
):
    user = setup_oauth_clients["unrelated_user"]
    if slug == "deleted-event":
        async with get_session() as db:
            db.add(Event(slug=slug, display_name="Owned Event", deleted_at=datetime.now(timezone.utc)))
    params = authorization_query(developer_app, slug)
    async with _client() as c:
        c.cookies.set("user_token", create_user_token(user_id=user.id, email=user.email))
        page = await c.get("/oauth/authorize", params=params, headers={"Accept": "text/html"})
        assert page.status_code == 403
        async with get_session() as db:
            event_id = await db.scalar(select(Event.id).where(Event.slug == slug))
        if event_id is not None:
            allow = await c.post("/oauth/authorize", data=_allow_form(developer_app, event_id))
            assert allow.status_code == 403
        assert user.email in page.text and slug in page.text and "Event owner" in page.text
        assert "Owned Event" not in page.text and 'name="event_id"' not in page.text
        assert "Switch account" in page.text
        link = unescape(page.text.split('href="/login?', 1)[1].split('"', 1)[0])
        query = parse_qs(link)
        assert query["switch"] == ["1"]
        assert query["email"] == [params["login_hint"]]
        retry = urlsplit(query["next"][0])
        assert not retry.netloc and retry.path == "/oauth/authorize"
        assert parse_qs(retry.query) == {k: [v] for k, v in params.items()}
        assert (await c.get(f"/login?{link}")).status_code == 200
    async with get_session() as db:
        assert await db.scalar(select(Event.id).where(Event.slug == "new-event")) is None
        assert await db.scalar(select(OAuthAuthorizationCode.id)) is None


@pytest.mark.anyio
async def test_app_registration_failure_does_not_send_the_owner_to_switch_accounts(setup_oauth_clients, developer_app):
    owner = setup_oauth_clients["user"]
    params = {**authorization_query(developer_app, "owned-event"), "scope": "webhooks:manage"}
    async with _client() as c:
        c.cookies.set("user_token", create_user_token(user_id=owner.id, email=owner.email))
        response = await c.get("/oauth/authorize", params=params, headers={"Accept": "text/html"})
        assert response.status_code == 403
        assert "app administrator" in response.text
        assert "Switch account" not in response.text
        api = await c.get("/oauth/authorize", params=params)
        assert api.status_code == 403
        assert api.json() == {"detail": "You do not have permission to grant the requested scopes for this event."}


@pytest.mark.anyio
async def test_app_can_require_all_scopes_without_changing_partial_consent(setup_oauth_clients, developer_app):
    user = setup_oauth_clients["unrelated_user"]
    event = setup_oauth_clients["event"]
    async with get_session() as db:
        db.add(EventMembership(user_id=user.id, event_id=event.id, role=ROOM_COORDINATOR))
        client = await db.get(OAuthClient, developer_app.id)
        client.scopes_requested = ["rooms:read", "events:write"]
    params = {**authorization_query(developer_app, event.slug), "scope": "rooms:read events:write"}
    async with _client() as c:
        c.cookies.set("user_token", create_user_token(user_id=user.id, email=user.email))
        partial = await c.get("/oauth/authorize", params=params)
        assert partial.status_code == 200
        assert 'name="scope" value="rooms:read"' in partial.text
        denied = await c.get(
            "/oauth/authorize", params={**params, "require_all_scopes": "true"}, headers={"Accept": "text/html"}
        )
        assert denied.status_code == 403 and "Switch account" in denied.text
        # Permissions can change between loading a consent form and submitting it.
        form = {**_allow_form(developer_app, event.id), "scope": params["scope"], "require_all_scopes": "true"}
        assert (await c.post("/oauth/authorize", data=form)).status_code == 403
        owner = setup_oauth_clients["user"]
        c.cookies.set("user_token", create_user_token(user_id=owner.id, email=owner.email))
        consent = await c.get("/oauth/authorize", params={**params, "require_all_scopes": "true"})
        assert consent.status_code == 200
        assert 'name="require_all_scopes" value="true"' in consent.text
        assert (await c.post("/oauth/authorize", data=form)).status_code == 303


@pytest.mark.anyio
async def test_developer_app_token_exchange_never_grants_ownership(setup_oauth_clients, developer_app):
    """A Room coordinator connecting a developer app keeps their role and gets coordinator scopes only."""
    coordinator = setup_oauth_clients["unrelated_user"]
    event = setup_oauth_clients["event"]
    async with get_session() as session:
        session.add(EventMembership(user_id=coordinator.id, event_id=event.id, role="room_coordinator"))
    async with get_session() as session:
        app_client = await session.get(OAuthClient, developer_app.id)
        app_client.scopes_requested = ["events:write", "events:read", "rooms:read"]
    async with _client() as c:
        form = {**_allow_form(developer_app, event.id), "scope": "events:write events:read rooms:read"}
        token_data = await _code_for(c, developer_app, coordinator, event.id, form=form)
        res = await c.post("/oauth/token", data=token_data)
    assert res.status_code == 200
    assert res.json()["scope"] == "rooms:read"
    assert await _role(coordinator.id, event.id) == "room_coordinator"


@pytest.mark.anyio
async def test_developer_app_works_for_the_owners_own_event(setup_oauth_clients, developer_app):
    """An event owner can still connect any app to their event, with or without ``event``."""
    owner = setup_oauth_clients["user"]
    event = setup_oauth_clients["event"]
    async with _client() as c:
        token_data = await _code_for(c, developer_app, owner, event.id)
        res = await c.post("/oauth/token", data=token_data)
    assert res.status_code == 200
    assert res.json()["event"] == event.slug
    assert await _role(owner.id, event.id) == "event_owner"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("configured", "client_id", "is_confidential", "expected"),
    [
        (" test_confidential_client , other ,,", "test_confidential_client", True, True),
        ("test_confidential_client", "test_confidential_client", False, False),
        ("test_confidential_client", "developer_app", True, False),
        ("", "test_confidential_client", True, False),
    ],
)
async def test_is_trusted_client(monkeypatch, configured, client_id, is_confidential, expected):
    """Only a listed client that holds a secret is trusted; a public client cannot prove who it is."""
    monkeypatch.setattr(settings, "oauth_trusted_client_ids", configured)
    client = OAuthClient(client_id=client_id, is_confidential=is_confidential)
    assert is_trusted_client(client) is expected
