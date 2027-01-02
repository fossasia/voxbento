"""Tests for the Website Embed Widget (Room & Booth copy-paste embeds)."""

from __future__ import annotations

import json
import re
import uuid
from types import SimpleNamespace

import anyio
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from fastapi_app import app
from portal.auth import ADMIN_CSRF_COOKIE, create_user_token, decode_token, generate_admin_csrf_token, hash_widget_key
from portal.booth_identity import make_booth_id
from portal.config import settings
from portal.database import (
    configure,
    create_booth,
    create_event,
    create_room,
    create_user,
    dispose,
    get_room_by_id,
    get_session,
    init_db,
)
from portal.models import EventMembership, RoomTranslationLanguage
from portal.roles import EVENT_OWNER, ROOM_COORDINATOR

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Initialise an in-memory SQLite database before each test, matching the
    pattern used by test_fastapi_app.py so the widget tests work in CI where
    there is no pre-existing database."""
    from portal.config import settings

    monkeypatch.setattr(settings, "debug", True)
    configure("sqlite+aiosqlite://")
    anyio.run(init_db)
    yield
    anyio.run(dispose)


def _seed_widget_fixture(slug_prefix: str) -> SimpleNamespace:
    slug = f"{slug_prefix}-{uuid.uuid4().hex[:8]}"

    async def setup() -> SimpleNamespace:
        async with get_session() as session:
            owner = await create_user(
                session, email=f"{slug}-owner@example.com", display_name="Owner", email_verified=True
            )
            coord = await create_user(
                session, email=f"{slug}-coord@example.com", display_name="Coord", email_verified=True
            )
            ev = await create_event(session, slug=slug, display_name="Widget Conf")
            session.add(EventMembership(user_id=owner.id, event_id=ev.id, role=EVENT_OWNER))
            session.add(EventMembership(user_id=coord.id, event_id=ev.id, role=ROOM_COORDINATOR))
            room = await create_room(session, event_id=ev.id, display_name="Main Hall")
            room.meeting_agent_enabled = True
            room.floor_translation_enabled = True
            room.floor_tts_enabled = True
            session.add(
                RoomTranslationLanguage(
                    room_id=room.id,
                    language_code="fr",
                    language_name="French",
                    enabled=True,
                    tts_enabled=True,
                )
            )
            other_room = await create_room(session, event_id=ev.id, display_name="Side Hall")
            booth = await create_booth(
                session,
                event_id=ev.id,
                room_id=room.id,
                language_code="es",
                language_name="Spanish",
            )
            await session.flush()
            return SimpleNamespace(
                event_id=ev.id,
                event_slug=ev.slug,
                room_id=room.id,
                other_room_id=other_room.id,
                booth_id=booth.id,
                owner_token=create_user_token(user_id=owner.id, email=owner.email, is_admin=False),
                coord_token=create_user_token(user_id=coord.id, email=coord.email, is_admin=False),
            )

    return anyio.run(setup)


def _csrf_cookie_and_token(user_token: str, event_id: int, room_id: int) -> tuple[dict[str, str], str]:
    c = TestClient(app)
    c.cookies.set("user_token", user_token)
    page = c.get(f"/workspace/events/{event_id}/rooms/{room_id}/")
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
    assert match, "csrf_token not found in room page"
    return dict(c.cookies), match.group(1)


def _extract_embed_config(html: str) -> dict:
    match = re.search(r'<script type="application/json" id="embed-config">(.*?)</script>', html, re.S)
    assert match, "embed-config JSON block not found"
    return json.loads(match.group(1))


def test_widget_enable_rotate_disable_and_permissions():
    fx = _seed_widget_fixture("widget-perm")
    owner_cookies, csrf = _csrf_cookie_and_token(fx.owner_token, fx.event_id, fx.room_id)
    coord_csrf = generate_admin_csrf_token(str(decode_token(fx.coord_token)["jti"]))
    coord_cookies = {"user_token": fx.coord_token, ADMIN_CSRF_COOKIE: coord_csrf}

    # Coordinator cannot enable widget (valid CSRF, rejected by owner permission check)
    res = client.post(
        f"/admin/events/{fx.event_id}/rooms/{fx.room_id}/widget/enable",
        cookies=coord_cookies,
        data={"csrf_token": coord_csrf},
        follow_redirects=False,
    )
    assert res.status_code == 403

    # Owner can enable via /workspace/...
    res = client.post(
        f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/widget/enable",
        cookies=owner_cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"].endswith(f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/#widget")

    async def read_key() -> str | None:
        async with get_session() as session:
            r = await get_room_by_id(session, fx.room_id)
            return r.widget_key if r else None

    key1 = anyio.run(read_key)
    assert key1 and len(key1) >= 20

    # Re-enabling without rotate=1 preserves the existing key
    res = client.post(
        f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/widget/enable",
        cookies=owner_cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert anyio.run(read_key) == key1

    # Rotating with rotate=1 produces a new key
    res = client.post(
        f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/widget/enable",
        cookies=owner_cookies,
        data={"csrf_token": csrf, "booth_id": str(fx.booth_id), "rotate": "1"},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"].endswith(f"/booths/{fx.booth_id}/")
    key2 = anyio.run(read_key)
    assert key2 and key2 != key1

    # Disabling clears widget_key
    res = client.post(
        f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/widget/disable",
        cookies=owner_cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert anyio.run(read_key) is None


def test_widget_routes_auth_headers_channels_and_session_refresh(monkeypatch):
    fx = _seed_widget_fixture("widget-play")
    owner_cookies, csrf = _csrf_cookie_and_token(fx.owner_token, fx.event_id, fx.room_id)

    # Disabled by default -> 403
    assert client.get(f"/widget/{fx.event_slug}/{fx.room_id}?key=anything").status_code == 403

    # Enable widget
    client.post(
        f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/widget/enable",
        cookies=owner_cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )

    async def get_key() -> str:
        async with get_session() as session:
            r = await get_room_by_id(session, fx.room_id)
            assert r and r.widget_key
            return r.widget_key

    key = anyio.run(get_key)

    # Wrong key or cross-room key -> 403
    assert client.get(f"/widget/{fx.event_slug}/{fx.room_id}?key=wrong").status_code == 403
    assert client.get(f"/widget/{fx.event_slug}/{fx.other_room_id}?key={key}").status_code == 403

    # Valid room widget -> 200 with multi-language channels, security headers, fresh embed JWT
    res = client.get(f"/widget/{fx.event_slug}/{fx.room_id}?key={key}&theme=light&captions=true")
    assert res.status_code == 200, res.text
    assert res.headers.get("referrer-policy") == "no-referrer"
    assert res.headers.get("cache-control") == "no-store, private"
    assert "frame-ancestors" in res.headers.get("content-security-policy", "")
    assert 'id="embed-channel-select"' in res.text

    cfg = _extract_embed_config(res.text)
    payload = decode_token(cfg["token"])
    assert payload["purpose"] == "embed"
    assert payload["event_slug"] == fx.event_slug
    assert payload["room_id"] == fx.room_id
    assert cfg["session_url"] == f"/widget/{fx.event_slug}/{fx.room_id}/session"
    keys = [c["key"] for c in cfg["channels"]]
    assert "floor" in keys and "es" in keys and "fr" in keys

    # Single-channel booth widget -> 200 without channel switcher
    res_booth = client.get(f"/widget/{fx.event_slug}/{fx.room_id}/es?key={key}")
    assert res_booth.status_code == 200
    assert 'id="embed-channel-select"' not in res_booth.text

    # Session refresh endpoint mints fresh room-scoped embed JWT
    res_sess = client.get(f"/widget/{fx.event_slug}/{fx.room_id}/session?key={key}")
    assert res_sess.status_code == 200
    refreshed = decode_token(res_sess.json()["token"])
    assert refreshed["purpose"] == "embed"
    assert refreshed["event_slug"] == fx.event_slug
    assert refreshed["room_id"] == fx.room_id

    # Room & Booth detail pages render widget builders
    room_page = client.get(
        f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/",
        cookies=owner_cookies,
    )
    assert room_page.status_code == 200
    assert 'id="room-widget-builder"' in room_page.text

    booth_page = client.get(
        f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/booths/{fx.booth_id}/",
        cookies=owner_cookies,
    )
    assert booth_page.status_code == 200
    assert 'id="booth-widget-builder"' in booth_page.text

    # Coordinator sees read-only widget builder on room and booth pages, but not owner-only forms
    coord_room_page = client.get(
        f"/admin/events/{fx.event_id}/rooms/{fx.room_id}/",
        cookies={"user_token": fx.coord_token},
    )
    assert coord_room_page.status_code == 200
    assert 'id="room-widget-builder"' in coord_room_page.text
    assert "/widget/enable" not in coord_room_page.text
    assert "/widget/disable" not in coord_room_page.text

    coord_booth_page = client.get(
        f"/admin/events/{fx.event_id}/rooms/{fx.room_id}/booths/{fx.booth_id}/",
        cookies={"user_token": fx.coord_token},
    )
    assert coord_booth_page.status_code == 200
    assert 'id="booth-widget-builder"' in coord_booth_page.text
    assert "/widget/enable" not in coord_booth_page.text
    assert "/widget/disable" not in coord_booth_page.text

    # When EMBED_ALLOWED_ORIGINS is set, widget routes still allow 'self' for admin live previews
    monkeypatch.setattr(settings, "embed_allowed_origins", "https://partner.example.com")
    res_scoped = client.get(f"/widget/{fx.event_slug}/{fx.room_id}?key={key}")
    assert res_scoped.status_code == 200
    assert res_scoped.headers.get("content-security-policy") == "frame-ancestors 'self' https://partner.example.com"
    res_booth_scoped = client.get(f"/widget/{fx.event_slug}/{fx.room_id}/es?key={key}")
    assert res_booth_scoped.status_code == 200
    assert res_booth_scoped.headers.get("content-security-policy") == "frame-ancestors 'self' https://partner.example.com"


def test_widget_rotate_and_disable_revoke_active_streams():
    """Rotating or disabling a widget key immediately closes active caption and TTS sockets with 4003."""
    fx = _seed_widget_fixture("widget-revoke")
    owner_cookies, csrf = _csrf_cookie_and_token(fx.owner_token, fx.event_id, fx.room_id)
    booth_id = make_booth_id(fx.event_slug, fx.room_id, "es")

    client.post(
        f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/widget/enable",
        cookies=owner_cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )

    async def read_key() -> str | None:
        async with get_session() as session:
            r = await get_room_by_id(session, fx.room_id)
            return r.widget_key if r else None

    key1 = anyio.run(read_key)
    assert key1

    # Mint widget token carrying key1's fingerprint
    res_sess = client.get(f"/widget/{fx.event_slug}/{fx.room_id}/session?key={key1}")
    assert res_sess.status_code == 200
    token1 = res_sess.json()["token"]
    assert decode_token(token1)["wkh"] == hash_widget_key(key1)

    # Rotate while both caption and TTS WebSockets are connected -> both close immediately with 4003
    with (
        client.websocket_connect(f"/ws/captions/{booth_id}?token={token1}") as ws_cap,
        client.websocket_connect(f"/ws/tts/{fx.room_id}/es/{booth_id}?token={token1}") as ws_tts,
    ):
        res = client.post(
            f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/widget/enable",
            cookies=owner_cookies,
            data={"csrf_token": csrf, "rotate": "1"},
            follow_redirects=False,
        )
        assert res.status_code == 303

        with pytest.raises(WebSocketDisconnect) as cap_exc:
            while True:
                ws_cap.receive_text()
        assert cap_exc.value.code == 4003

        with pytest.raises(WebSocketDisconnect) as tts_exc:
            while True:
                ws_tts.receive_bytes()
        assert tts_exc.value.code == 4003

    # Reconnecting with the rotated-out token is rejected with 4003
    with client.websocket_connect(f"/ws/captions/{booth_id}?token={token1}") as ws_cap_old:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws_cap_old.receive_text()
        assert exc.value.code == 4003

    with client.websocket_connect(f"/ws/tts/{fx.room_id}/es/{booth_id}?token={token1}") as ws_tts_old:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws_tts_old.receive_bytes()
        assert exc.value.code == 4003

    # Obtain a fresh token for the rotated key, then disable while connected -> closes with 4003
    key2 = anyio.run(read_key)
    assert key2 and key2 != key1
    res_sess2 = client.get(f"/widget/{fx.event_slug}/{fx.room_id}/session?key={key2}")
    assert res_sess2.status_code == 200
    token2 = res_sess2.json()["token"]

    with (
        client.websocket_connect(f"/ws/captions/{booth_id}?token={token2}") as ws_cap2,
        client.websocket_connect(f"/ws/tts/{fx.room_id}/es/{booth_id}?token={token2}") as ws_tts2,
    ):
        res_dis = client.post(
            f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/widget/disable",
            cookies=owner_cookies,
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        assert res_dis.status_code == 303

        with pytest.raises(WebSocketDisconnect) as cap_exc2:
            while True:
                ws_cap2.receive_text()
        assert cap_exc2.value.code == 4003

        with pytest.raises(WebSocketDisconnect) as tts_exc2:
            while True:
                ws_tts2.receive_bytes()
        assert tts_exc2.value.code == 4003


def test_widget_caption_post_add_db_error_closes_1011_and_recovers(monkeypatch):
    """A DB failure during post-registration widget recheck closes with retryable 1011, then recovers."""
    from sqlalchemy.exc import OperationalError

    import portal.websockets.handlers as handlers

    fx = _seed_widget_fixture("widget-db-blip")
    owner_cookies, csrf = _csrf_cookie_and_token(fx.owner_token, fx.event_id, fx.room_id)
    booth_id = make_booth_id(fx.event_slug, fx.room_id, "es")

    client.post(
        f"/workspace/events/{fx.event_id}/rooms/{fx.room_id}/widget/enable",
        cookies=owner_cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )

    async def read_key() -> str | None:
        async with get_session() as session:
            r = await get_room_by_id(session, fx.room_id)
            return r.widget_key if r else None

    key = anyio.run(read_key)
    assert key
    token = client.get(f"/widget/{fx.event_slug}/{fx.room_id}/session?key={key}").json()["token"]

    orig_check = handlers._is_widget_token_active
    calls = 0

    async def flaky_check(room_id: int, token_wkh: str) -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OperationalError("SELECT 1", {}, RuntimeError("temporary db blip"))
        return await orig_check(room_id, token_wkh)

    monkeypatch.setattr(handlers, "_is_widget_token_active", flaky_check)

    # First connection passes admission (call 1), fails post-add recheck (call 2) -> 1011
    with client.websocket_connect(f"/ws/captions/{booth_id}?token={token}") as ws_fail:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws_fail.receive_text()
        assert exc.value.code == 1011

    # After DB recovers, a subsequent connection succeeds (calls 3 & 4)
    with client.websocket_connect(f"/ws/captions/{booth_id}?token={token}") as ws_ok:
        assert calls >= 4
        ws_ok.close()
