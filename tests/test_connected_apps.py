"""An Event owner sees which apps are connected to the event and can disconnect them."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from fastapi_app import app
from portal.connected_apps import disconnect_app, list_connected_apps
from portal.database import create_event, create_user, get_session, set_event_membership
from portal.models import (
    DeveloperAccount,
    OAuthClient,
    OAuthConsentGrant,
    OAuthToken,
    WebhookDelivery,
    WebhookSubscription,
)
from portal.roles import EVENT_OWNER
from portal.webhooks.events import ALL_WEBHOOK_EVENTS, CONNECTION_REVOKED
from tests.test_admin_panel import _admin_csrf, admin_cookie, seeded_admin, setup_db  # noqa: F401

pytestmark = pytest.mark.anyio

NOW = datetime.now(timezone.utc)


async def _connect(event_id: int, name: str, *, expires_in: int = 3600, refresh: bool = True) -> int:
    async with get_session() as s:
        email = f"{name}-{event_id}@example.com"
        user = await create_user(s, email=email, display_name=f"Owner of {name}", password_hash="x")
        await set_event_membership(s, user_id=user.id, event_id=event_id, role=EVENT_OWNER)
        account = DeveloperAccount(user_id=user.id, status="approved")
        s.add(account)
        await s.flush()
        client = OAuthClient(developer_account_id=account.id, client_id=email, name=name)
        s.add_all(
            [
                client,
                WebhookSubscription(
                    developer_account_id=account.id,
                    target_url="https://example.com/hook",
                    event_types=list(ALL_WEBHOOK_EVENTS),
                    secret_key="s",
                ),
            ]
        )
        await s.flush()
        s.add_all(
            [
                OAuthConsentGrant(
                    client_id=client.id, user_id=user.id, event_id=event_id, granted_at=NOW - timedelta(days=9)
                ),
                OAuthToken(
                    client_id=client.id,
                    user_id=user.id,
                    event_id=event_id,
                    scopes=["rooms:write"],
                    access_token_hash=hashlib.sha256(email.encode()).hexdigest(),
                    refresh_token_hash=hashlib.sha256(f"r{email}".encode()).hexdigest() if refresh else None,
                    expires_at=NOW + timedelta(seconds=expires_in),
                ),
            ]
        )
        return client.id


async def _event(slug: str) -> int:
    async with get_session() as s:
        return (await create_event(s, slug=slug, display_name=slug.title())).id


async def test_an_app_stays_listed_while_it_can_renew_its_access():
    event_id = await _event("apps-list")
    await _connect(event_id, "eventyay", expires_in=-60)
    await _connect(event_id, "expired", expires_in=-60, refresh=False)
    await _connect(await _event("apps-other"), "elsewhere")
    async with get_session() as s:
        [connected] = await list_connected_apps(s, event_id)
    assert (connected.name, connected.connected_by) == ("eventyay", "Owner of eventyay")
    assert connected.connected_at.date() == (NOW - timedelta(days=9)).date()


async def test_disconnecting_ends_access_and_tells_only_that_app():
    event_id = await _event("apps-end")
    client_id = await _connect(event_id, "eventyay")
    other_id = await _connect(event_id, "other")
    async with get_session() as s:
        assert await disconnect_app(s, event_id, client_id) is True
    async with get_session() as s:
        assert await disconnect_app(s, event_id, client_id) is False
        assert [a.client_id for a in await list_connected_apps(s, event_id)] == [other_id]
        assert await s.scalar(select(OAuthConsentGrant).where(OAuthConsentGrant.client_id == client_id)) is None
        [delivery] = (
            await s.scalars(select(WebhookDelivery).where(WebhookDelivery.event_type == CONNECTION_REVOKED))
        ).all()
    assert delivery.payload["event_slug"] == "apps-end"


async def test_the_event_page_lists_and_disconnects_apps(admin_cookie):  # noqa: F811
    event_id = await _event("apps-page")
    client_id = await _connect(event_id, "eventyay")
    url = f"/admin/events/{event_id}/"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert "Connected apps (1)" in (await client.get(url, cookies=admin_cookie)).text
        cookies, csrf_token = await _admin_csrf(client, admin_cookie)
        disconnect = f"{url}apps/{client_id}/disconnect"
        assert (await client.post(disconnect, cookies=admin_cookie)).status_code == 403
        response = await client.post(disconnect, data={"csrf_token": csrf_token}, cookies=cookies)
        assert response.status_code == 303
        assert "Connected apps" not in (await client.get(url, cookies=admin_cookie)).text
