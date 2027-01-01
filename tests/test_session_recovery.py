"""Account recovery and access revocation must invalidate previously issued credentials."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from starlette.websockets import WebSocketDisconnect

import portal.websockets.handlers as handlers
from fastapi_app import app
from portal.auth import create_listener_token, create_participant_token, create_user_token, decode_token, hash_password
from portal.config import settings
from portal.database import (
    configure,
    create_auth_token,
    create_booth,
    create_event,
    create_invite_token,
    create_room,
    create_user,
    dispose,
    get_session,
    get_user_by_id,
    init_db,
    remove_event_membership,
    set_event_membership,
)
from portal.join_code_limit import (
    JOIN_CODE_RATE_LIMIT,
    JOIN_CODE_RATE_WINDOW_SECONDS,
    JoinCodeThrottled,
    _join_code_attempts,
    verify_join_code,
)
from portal.models import Event, Room, User
from portal.roles import EVENT_OWNER, INTERPRETER
from portal.user_admin import set_user_access
from portal.websockets.manager import REASON_SESSION_EXPIRED, manager, tts_manager

_PASSWORD_HASH = hash_password("old-recovery-password")


def _expect_refusal(ws, timeout: float = 5.0) -> None:
    """Read a socket the server should refuse, raising its WebSocketDisconnect.

    The refusal comes after accept(), so it is the first frame. Fail instead of
    hanging if the server let the socket in.
    """
    outcome: list[BaseException] = []

    def read() -> None:
        try:
            ws.receive_bytes()
        except BaseException as exc:  # handed to the test thread below
            outcome.append(exc)
        else:
            outcome.append(AssertionError("the server sent data instead of refusing the socket"))

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout)
    if not outcome:
        pytest.fail("the server kept the socket open instead of refusing it")
    raise outcome[0]


@pytest.fixture
def recovery(monkeypatch):
    @asynccontextmanager
    async def lifespan(app):
        # These tests exercise routes and database commits without external media workers.
        yield

    monkeypatch.setattr(app.router, "lifespan_context", lifespan)
    monkeypatch.setattr(settings, "booth_access_token", "recovery-test-access")
    # Recheck on every bundle so a revocation is observed by the next broadcast in these tests.
    monkeypatch.setattr(tts_manager, "reauthorize_seconds", 0)

    async def setup():
        configure("sqlite+aiosqlite://")
        await init_db()
        async with get_session() as db:
            actor = await create_user(db, email="actor@example.com", display_name="Actor", is_admin=True)
            target = await create_user(
                db,
                email="target@example.com",
                display_name="Target",
                is_admin=True,
                email_verified=True,
                password_hash=_PASSWORD_HASH,
            )
            event = await create_event(db, slug="recovery-test", display_name="Private event")
            room = await create_room(db, event_id=event.id, display_name="Private room")
            booth = await create_booth(
                db,
                event_id=event.id,
                room_id=room.id,
                language_code="en",
                language_name="English",
            )
        return actor, target, event, room, booth

    rows = asyncio.run(setup())
    with TestClient(app, base_url="https://testserver") as client:
        yield client, rows
    asyncio.run(dispose())


def old_token(user: User) -> str:
    payload = decode_token(create_user_token(user_id=user.id, email=user.email, is_admin=user.is_admin))
    payload["iat"] = int((datetime.now(timezone.utc) - timedelta(minutes=10)).timestamp())
    return jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256")


def reset_password(client: TestClient, user: User):
    async def issue_reset():
        async with get_session() as db:
            return await create_auth_token(db, user_id=user.id, token_type="password_reset")

    reset = asyncio.run(issue_reset())
    return client.post(f"/auth/reset/{reset.jti}", data={"password": "new-recovery-password"}, follow_redirects=False)


def tts_path(room: Room) -> str:
    return f"/ws/tts/{room.id}/en/recovery-test-{room.id}-en"


def broadcast(client: TestClient, room: Room) -> None:
    client.portal.call(
        tts_manager.broadcast_bundle,
        room.id,
        "en",
        f"recovery-test-{room.id}-en",
        b"private-pcm",
        "recovery-segment",
        1,
        "Confidential speech",
        "Private translation",
    )


@pytest.mark.parametrize("endpoint", ["/admin/users/", "/account", "/api/events/recovery-test/booths"])
def test_password_reset_rejects_old_cookie_and_preserves_recovery_session(recovery, endpoint):
    client, (_, target, _, _, _) = recovery
    stolen = old_token(target)
    client.cookies.set("user_token", stolen)
    assert client.get(endpoint, follow_redirects=False).status_code == 200
    client.cookies.clear()
    response = reset_password(client, target)
    assert response.status_code == 303
    assert client.get(endpoint, follow_redirects=False).status_code == 200
    client.cookies.clear()
    client.cookies.set("user_token", stolen)
    assert client.get(endpoint, follow_redirects=False).status_code in (303, 401, 403)


@pytest.mark.parametrize("change", ["admin", "active", "delete"])
@pytest.mark.parametrize("transport", ["query", "cookie"])
def test_revoked_admin_cannot_open_tts(recovery, change, transport):
    client, (actor, target, _, room, _) = recovery
    token = old_token(target)

    async def revoke():
        async with get_session() as db:
            if change == "delete":
                await db.delete(await get_user_by_id(db, target.id))
            else:
                await set_user_access(db, actor_id=actor.id, user_id=target.id, field=change, value=False)

    asyncio.run(revoke())
    path = tts_path(room)
    if transport == "query":
        path += "?token=" + token
    else:
        client.cookies.set("user_token", token)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(path) as ws:
            _expect_refusal(ws)
    assert exc.value.code == 4003


@pytest.mark.parametrize("credential", ["admin", "listener", "invite", "owner"])
def test_valid_tts_credentials_receive_bundles(recovery, credential):
    client, (_, target, event, room, booth) = recovery
    if credential == "listener":
        token = create_listener_token(event_slug=event.slug)
    elif credential == "invite":
        token = create_participant_token(
            booth_id=booth.id,
            role=INTERPRETER,
            event_slug=event.slug,
            room_id=room.id,
            language_code="en",
        )
    else:
        if credential == "owner":

            async def assign():
                async with get_session() as db:
                    user = await get_user_by_id(db, target.id)
                    user.is_admin = False
                    await set_event_membership(db, user_id=target.id, event_id=event.id, role=EVENT_OWNER)

            asyncio.run(assign())
        token = create_user_token(user_id=target.id, email=target.email, is_admin=credential == "admin")
        client.cookies.set("user_token", token)
    path = tts_path(room)
    if credential in ("listener", "invite"):
        path += "?token=" + token
    with client.websocket_connect(path) as socket:
        broadcast(client, room)
        frame = socket.receive_bytes()
        assert b"Confidential speech" in frame
        assert frame.endswith(b"private-pcm")


@pytest.mark.parametrize("change", ["reset", "admin", "active", "delete"])
def test_existing_tts_subscriber_receives_no_bundle_after_revocation(recovery, change):
    client, (actor, target, _, room, _) = recovery
    token = old_token(target)
    with client.websocket_connect(tts_path(room) + "?token=" + token) as socket:
        broadcast(client, room)
        assert socket.receive_bytes().endswith(b"private-pcm")
        if change == "reset":
            assert reset_password(client, target).status_code == 303
        else:

            async def revoke():
                async with get_session() as db:
                    if change == "delete":
                        await db.delete(await get_user_by_id(db, target.id))
                    else:
                        await set_user_access(db, actor_id=actor.id, user_id=target.id, field=change, value=False)

            asyncio.run(revoke())
        broadcast(client, room)
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_bytes()
        assert exc.value.code == 4003


def test_old_cookie_cannot_reconnect_to_booth_after_password_reset(recovery):
    client, (_, target, _, room, _) = recovery
    token = old_token(target)
    assert reset_password(client, target).status_code == 303
    client.cookies.clear()
    client.cookies.set("user_token", token)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws/booth/recovery-test-{room.id}-en") as socket:
            socket.send_json({"type": "booth:join", "display_name": "Old session"})
            socket.receive_json()
    assert exc.value.code == 4003


@pytest.mark.parametrize("naive_cutoff", [False, True])
def test_new_session_in_same_second_as_revocation_is_usable(recovery, monkeypatch, naive_cutoff):
    import portal.auth as auth

    client, (_, target, _, _, _) = recovery
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=1)).replace(microsecond=600000)

    async def revoke():
        async with get_session() as db:
            user = await get_user_by_id(db, target.id)
            user.sessions_valid_after = cutoff.replace(tzinfo=None) if naive_cutoff else cutoff

    asyncio.run(revoke())

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cutoff + timedelta(microseconds=1)

    monkeypatch.setattr(auth, "datetime", Clock)
    token = create_user_token(user_id=target.id, email=target.email, is_admin=True)
    client.cookies.set("user_token", token)
    assert client.get("/admin/users/").status_code == 200
    payload = decode_token(token)
    payload["iat"] = int(cutoff.timestamp())
    client.cookies.clear()
    client.cookies.set("user_token", jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256"))
    assert client.get("/admin/users/", follow_redirects=False).status_code == 403


def test_password_reset_closes_existing_booth_socket(recovery):
    client, (_, target, _, room, _) = recovery
    client.cookies.set("user_token", old_token(target))
    with client.websocket_connect(f"/ws/booth/recovery-test-{room.id}-en") as socket:
        socket.send_json({"type": "booth:join", "display_name": "Old session"})
        assert socket.receive_json()["type"] == "booth:joined"
        client.cookies.clear()
        assert reset_password(client, target).status_code == 303
        with pytest.raises(WebSocketDisconnect) as exc:
            # Drain the initial state frame if it was queued before the reset.
            for _ in range(3):
                socket.receive_json()
        assert exc.value.code == 4003


@pytest.mark.parametrize("operation", ["set", "change", "remove"])
def test_password_api_revokes_credentials_and_closes_socket(recovery, operation):
    client, (_, target, _, room, _) = recovery

    async def prepare():
        async with get_session() as db:
            if operation == "set":
                (await get_user_by_id(db, target.id)).password_hash = None
            return await create_auth_token(db, user_id=target.id, token_type="magic_link")

    link = asyncio.run(prepare())
    token = create_user_token(user_id=target.id, email=target.email, is_admin=True)
    client.cookies.set("user_token", token)
    assert client.get("/account").status_code == 200
    path = f"/ws/booth/recovery-test-{room.id}-en"
    with client.websocket_connect(path) as socket:
        socket.send_json({"type": "booth:join", "display_name": "Previous session"})
        assert socket.receive_json()["type"] == "booth:joined"
        assert socket.receive_json()["type"] == "booth:state"
        response = client.post(
            "/api/auth/remove-password" if operation == "remove" else "/api/auth/set-password",
            json={
                "password": "old-recovery-password" if operation == "remove" else "new-password",
                "current_password": "old-recovery-password",
            },
            headers={"origin": "https://testserver"},
        )
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert "user_token" not in response.cookies
        with pytest.raises(WebSocketDisconnect) as exc:
            _expect_refusal(socket)
        assert exc.value.code == 4003
        assert exc.value.reason == REASON_SESSION_EXPIRED

    assert client.get("/account", follow_redirects=False).status_code == 303
    assert client.get("/admin/users/", follow_redirects=False).status_code == 403
    with client.websocket_connect(path) as socket:
        with pytest.raises(WebSocketDisconnect) as exc:
            _expect_refusal(socket)
        assert exc.value.code == 4003
    client.cookies.clear()
    assert client.get(f"/auth/magic/{link.jti}", follow_redirects=False).status_code == 400


@pytest.mark.parametrize("operation", ["set", "remove"])
@pytest.mark.parametrize("origin", [None, "https://evil.example", "null"])
@pytest.mark.parametrize("content_type", ["application/json", "text/plain"])
def test_password_api_rejects_untrusted_origin(recovery, operation, origin, content_type):
    client, (_, target, _, _, _) = recovery
    client.cookies.set("user_token", old_token(target))
    headers = {"content-type": content_type}
    if origin is not None:
        headers["origin"] = origin
    response = client.post(
        f"/api/auth/{operation}-password",
        content=json.dumps({"password": "old-recovery-password", "current_password": "old-recovery-password"}),
        headers=headers,
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid request origin."
    assert client.get("/account").status_code == 200


@pytest.mark.parametrize("operation", ["set", "remove"])
@pytest.mark.parametrize("failure", ["wrong_password", "invalid_password", "notice_failure"])
def test_failed_password_api_preserves_credentials(recovery, monkeypatch, operation, failure):
    client, (_, target, _, _, _) = recovery

    async def issue_link():
        async with get_session() as db:
            return await create_auth_token(db, user_id=target.id, token_type="magic_link")

    link = asyncio.run(issue_link())
    client.cookies.set("user_token", old_token(target))
    close = AsyncMock()
    monkeypatch.setattr(manager, "close_user_sessions", close)
    body = {
        "password": "old-recovery-password" if operation == "remove" else "new-password",
        "current_password": "old-recovery-password",
    }
    if failure == "wrong_password":
        body["password" if operation == "remove" else "current_password"] = "wrong-password"
    elif failure == "invalid_password":
        body["password"] = None
    else:
        monkeypatch.setattr("portal.routers.auth._queue_password_notice", AsyncMock(side_effect=RuntimeError("notice failed")))

    def submit():
        return client.post(f"/api/auth/{operation}-password", json=body, headers={"origin": "https://testserver"})

    if failure == "notice_failure":
        with pytest.raises(RuntimeError, match="notice failed"):
            submit()
    else:
        assert submit().status_code in (400, 403)
    close.assert_not_awaited()
    assert client.get("/account").status_code == 200

    async def check_unchanged():
        async with get_session() as db:
            user = await get_user_by_id(db, target.id)
            assert user.password_hash == _PASSWORD_HASH
            assert user.sessions_valid_after is None

    asyncio.run(check_unchanged())
    client.cookies.clear()
    assert client.get(f"/auth/magic/{link.jti}", follow_redirects=False).status_code == 303


def test_revoked_user_cookie_does_not_override_valid_listener_code(recovery):
    client, (actor, target, event, room, _) = recovery
    token = old_token(target)

    async def revoke():
        async with get_session() as db:
            await set_user_access(db, actor_id=actor.id, user_id=target.id, field="active", value=False)
            row = await db.get(Event, event.id)
            row.listener_join_code = "independent-listener-code"

    asyncio.run(revoke())
    client.cookies.set("user_token", token)
    client.cookies.set("listener_code_recovery-test", "independent-listener-code")
    with client.websocket_connect(tts_path(room)) as socket:
        broadcast(client, room)
        assert socket.receive_bytes().endswith(b"private-pcm")


@pytest.mark.parametrize("verified_before_limit", [False, True])
def test_tts_checks_budget_on_first_code_use_after_membership_loss(recovery, monkeypatch, verified_before_limit):
    client, (_, target, event, room, _) = recovery
    monkeypatch.setattr("portal.join_code_limit._join_code_attempts", OrderedDict())

    async def prepare() -> int:
        async with get_session() as db:
            user = await get_user_by_id(db, target.id)
            user.is_admin = False
            row = await db.get(Event, event.id)
            row.listener_join_code = "venue-listener-code"
            membership = await set_event_membership(db, user_id=target.id, event_id=event.id, role=EVENT_OWNER)
            return membership.id

    async def revoke() -> None:
        async with get_session() as db:
            assert await remove_event_membership(db, membership_id)

    membership_id = asyncio.run(prepare())
    client.cookies.set("user_token", create_user_token(user_id=target.id, email=target.email))
    client.cookies.set("listener_code_recovery-test", "venue-listener-code")
    with client.websocket_connect(tts_path(room)) as socket:
        broadcast(client, room)
        assert socket.receive_bytes().endswith(b"private-pcm")
        asyncio.run(revoke())
        if verified_before_limit:
            broadcast(client, room)
            assert socket.receive_bytes().endswith(b"private-pcm")

        for _ in range(JOIN_CODE_RATE_LIMIT):
            assert not verify_join_code("testclient", "wrong-guess", "venue-listener-code")
        broadcast(client, room)
        if verified_before_limit:
            assert socket.receive_bytes().endswith(b"private-pcm")
            return
        with pytest.raises(WebSocketDisconnect) as exc:
            _expect_refusal(socket)
        assert exc.value.code == 1008
        assert not tts_manager.has_listeners(room.id, "en", f"recovery-test-{room.id}-en")

    with client.websocket_connect(tts_path(room)) as retry:
        with pytest.raises(WebSocketDisconnect) as exc:
            _expect_refusal(retry)
        assert exc.value.code == 1008

    after_window = time.monotonic() + JOIN_CODE_RATE_WINDOW_SECONDS
    monkeypatch.setattr("portal.join_code_limit.time", SimpleNamespace(monotonic=lambda: after_window))
    with client.websocket_connect(tts_path(room)) as reconnected:
        broadcast(client, room)
        assert reconnected.receive_bytes().endswith(b"private-pcm")


@pytest.mark.parametrize("event_code", ["venue-listener-code", None])
def test_tts_rejects_a_listener_code_cookie_the_event_does_not_have(recovery, event_code):
    client, (_, _, event, room, _) = recovery

    async def set_code():
        async with get_session() as db:
            row = await db.get(Event, event.id)
            row.listener_join_code = event_code

    asyncio.run(set_code())
    client.cookies.set("listener_code_recovery-test", "wrong-listener-code")
    try:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(tts_path(room)) as ws:
                _expect_refusal(ws)
        assert exc.value.code == 4003
    finally:
        _join_code_attempts.clear()


# A regenerated code with non-ASCII characters must close the socket too, not fail the comparison.
@pytest.mark.parametrize("regenerated_code", ["regenerated-listener-code", "código-nuevo"])
def test_tts_listener_code_recheck_ignores_other_guesses_but_follows_code_changes(recovery, regenerated_code):
    client, (_, _, event, room, _) = recovery

    async def set_code(code):
        async with get_session() as db:
            row = await db.get(Event, event.id)
            row.listener_join_code = code

    asyncio.run(set_code("venue-listener-code"))
    client.cookies.set("listener_code_recovery-test", "venue-listener-code")
    try:
        with client.websocket_connect(tts_path(room)) as socket:
            # Someone else at the venue, behind the same IP, spends the whole guess budget.
            for _ in range(JOIN_CODE_RATE_LIMIT):
                verify_join_code("testclient", "wrong-guess", "venue-listener-code")
            with pytest.raises(JoinCodeThrottled):
                verify_join_code("testclient", "wrong-guess", "venue-listener-code")
            broadcast(client, room)
            assert socket.receive_bytes().endswith(b"private-pcm")

            asyncio.run(set_code(regenerated_code))
            broadcast(client, room)
            with pytest.raises(WebSocketDisconnect) as exc:
                socket.receive_bytes()
            assert exc.value.code == 4003
    finally:
        _join_code_attempts.clear()


def test_revoking_one_tts_subscriber_preserves_other_listeners(recovery):
    client, (actor, target, event, room, _) = recovery
    token = old_token(target)
    listener_token = create_listener_token(event_slug=event.slug)
    with (
        client.websocket_connect(tts_path(room) + "?token=" + token) as revoked_socket,
        client.websocket_connect(tts_path(room) + "?token=" + listener_token) as listener_socket,
    ):

        async def revoke():
            async with get_session() as db:
                await set_user_access(db, actor_id=actor.id, user_id=target.id, field="admin", value=False)

        asyncio.run(revoke())
        broadcast(client, room)
        assert listener_socket.receive_bytes().endswith(b"private-pcm")
        with pytest.raises(WebSocketDisconnect) as exc:
            revoked_socket.receive_bytes()
        assert exc.value.code == 4003


def test_existing_tts_subscriber_stops_when_token_expires(recovery, monkeypatch):
    client, (_, target, _, room, _) = recovery
    now = datetime.now(timezone.utc)
    payload = decode_token(old_token(target))
    payload["exp"] = (now + timedelta(seconds=60)).timestamp()
    token = jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(seconds=120)

    with client.websocket_connect(tts_path(room) + "?token=" + token) as socket:
        monkeypatch.setattr("jwt.api_jwt.datetime", Clock)
        broadcast(client, room)
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_bytes()
        assert exc.value.code == 4003


def test_reset_cookie_cannot_skip_password_on_hosting_invite(recovery):
    import hashlib

    from portal.models import TOKEN_TYPE_HOSTING_INVITE

    client, (_, target, _, _, _) = recovery
    stolen = old_token(target)
    raw_invite = "recovery-hosting-invite"

    async def invite():
        async with get_session() as db:
            return await create_auth_token(
                db,
                user_id=target.id,
                token_type=TOKEN_TYPE_HOSTING_INVITE,
                jti=hashlib.sha256(raw_invite.encode()).hexdigest(),
            )

    asyncio.run(invite())
    assert reset_password(client, target).status_code == 303
    client.cookies.clear()
    client.cookies.set("user_token", stolen)
    response = client.post(
        f"/invite/accept/{raw_invite}",
        data={},
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "user_token" not in response.cookies
    response = client.post(
        f"/invite/accept/{raw_invite}",
        data={"password": "new-recovery-password"},
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get("/admin/users/").status_code == 200


@pytest.mark.parametrize("cutoff_before_accept", [False, True])
def test_hosting_invite_snapshot_cannot_mint_valid_session_after_recovery(recovery, monkeypatch, cutoff_before_accept):
    import hashlib

    import portal.routers.auth as routes
    from portal.models import TOKEN_TYPE_HOSTING_INVITE

    client, (_, target, _, _, _) = recovery
    raw_invite = "overlapping-hosting-invite"

    async def invite():
        async with get_session() as db:
            await create_auth_token(
                db,
                user_id=target.id,
                token_type=TOKEN_TYPE_HOSTING_INVITE,
                jti=hashlib.sha256(raw_invite.encode()).hexdigest(),
            )

    asyncio.run(invite())
    original = routes.get_session

    @asynccontextmanager
    async def reset_after_snapshot():
        # The request reads the invite and the old password hash, then a reset commits
        # before the invite is claimed and the session cookie is issued.
        async with original() as db:
            execute = db.execute

            async def execute_then_reset(statement, *args, **kwargs):
                result = await execute(statement, *args, **kwargs)
                db.execute = execute
                async with get_session() as reset_db:
                    row = await get_user_by_id(reset_db, target.id)
                    row.password_hash = "replaced-password-hash"
                    row.sessions_valid_after = datetime.now(timezone.utc) - timedelta(
                        seconds=5 if cutoff_before_accept else 0
                    )
                return result

            db.execute = execute_then_reset
            yield db

    monkeypatch.setattr(routes, "get_session", reset_after_snapshot)
    response = client.post(
        f"/invite/accept/{raw_invite}",
        data={"password": "old-recovery-password"},
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get("/admin/users/", follow_redirects=False).status_code == 403


@pytest.mark.parametrize("channel", ["tts", "booth"])
@pytest.mark.parametrize("revoked_invite", [False, True])
def test_revoked_account_cookie_does_not_override_valid_invite(recovery, channel, revoked_invite):
    client, (_, target, event, room, booth) = recovery
    stolen = old_token(target)

    async def invitation():
        async with get_session() as db:
            token = await create_invite_token(db, booth_id=booth.id, role=INTERPRETER)
            if revoked_invite:
                token.revoked_at = datetime.now(timezone.utc)
            return token.public_id

    participant = create_participant_token(
        booth_id=booth.id,
        role=INTERPRETER,
        event_slug=event.slug,
        room_id=room.id,
        language_code="en",
        token_id=asyncio.run(invitation()),
    )
    assert reset_password(client, target).status_code == 303
    client.cookies.clear()
    client.cookies.set("user_token", stolen)
    client.cookies.set("session_token", participant)
    path = tts_path(room) if channel == "tts" else f"/ws/booth/recovery-test-{room.id}-en"
    if revoked_invite:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(path) as ws:
                _expect_refusal(ws)
        assert exc.value.code == 4003
        return
    with client.websocket_connect(path) as socket:
        if channel == "tts":
            broadcast(client, room)
            assert socket.receive_bytes().endswith(b"private-pcm")
        else:
            socket.send_json({"type": "booth:join", "display_name": "Invited interpreter"})
            assert socket.receive_json()["type"] == "booth:joined"
            # The test client cancels the server task on close. Leave and wait for the state it sends
            # so the join's database writes are done first; a cancel mid-write can hang the client.
            socket.send_json({"type": "booth:leave"})
            states = [socket.receive_json()["type"] for _ in range(2)]
            assert states == ["booth:state", "booth:state"]


@pytest.mark.anyio
async def test_tts_authorization_database_failure_withholds_bundle_and_keeps_subscriber():
    from sqlalchemy.exc import OperationalError

    from portal.websockets.manager import TTSConnectionManager

    class Socket:
        def __init__(self):
            self.frames = []
            self.closed = None

        async def send_bytes(self, data):
            self.frames.append(data)

        async def close(self, code=1000, reason=""):
            self.closed = code

    database_up = False

    async def authorize():
        if not database_up:
            raise OperationalError("SELECT users", {}, RuntimeError("database unavailable"))

    socket = Socket()
    manager = TTSConnectionManager()
    manager.add(socket, 1, "en", "recovery-test-1-en", authorize=authorize)
    await manager.broadcast_bundle(1, "en", "recovery-test-1-en", b"private", "segment", 1)
    assert socket.frames == []
    assert socket.closed is None
    assert manager.has_listeners(1, "en", "recovery-test-1-en")

    database_up = True
    await manager.broadcast_bundle(1, "en", "recovery-test-1-en", b"private", "segment", 2)
    assert len(socket.frames) == 1


@pytest.mark.anyio
async def test_tts_rechecks_authorization_once_per_window():
    from portal.auth import WSAuthError
    from portal.websockets.manager import TTSConnectionManager

    frames = []
    closed = []

    class Socket:
        async def send_bytes(self, data):
            frames.append(data)

        async def close(self, code=1000, reason=""):
            closed.append(code)

    calls = 0
    revoked = False

    async def authorize():
        nonlocal calls
        calls += 1
        if revoked:
            raise WSAuthError("Revoked")

    manager = TTSConnectionManager(reauthorize_seconds=60)
    manager.add(Socket(), 1, "en", "recovery-test-1-en", authorize=authorize)
    for seq in (1, 2, 3):
        await manager.broadcast_bundle(1, "en", "recovery-test-1-en", b"pcm", "segment", seq)
    assert calls == 1
    assert len(frames) == 3

    revoked = True
    manager.reauthorize_seconds = 0
    await manager.broadcast_bundle(1, "en", "recovery-test-1-en", b"pcm", "segment", 4)
    assert calls == 2
    assert len(frames) == 3
    assert closed == [4003]
    assert not manager.has_listeners(1, "en", "recovery-test-1-en")


@pytest.mark.anyio
async def test_tts_bounds_concurrent_authorization_checks():
    from portal.websockets.manager import TTSConnectionManager

    running = 0
    peak = 0

    class Socket:
        async def send_bytes(self, data):
            pass

    async def authorize():
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    manager = TTSConnectionManager(max_concurrent_authorizations=2)
    for _ in range(6):
        manager.add(Socket(), 1, "en", "recovery-test-1-en", authorize=authorize)
    await manager.broadcast_bundle(1, "en", "recovery-test-1-en", b"pcm", "segment", 1)
    assert peak == 2


def test_listener_routes_reject_reset_account_cookie_without_join_code(recovery):
    client, (_, target, _, room, _) = recovery
    stolen = old_token(target)
    assert reset_password(client, target).status_code == 303
    client.cookies.clear()
    client.cookies.set("user_token", stolen)
    response = client.get(f"/listener/recovery-test/rooms/{room.id}/audio-delay")
    assert response.status_code == 403
    page = client.get("/listener/recovery-test")
    assert "listener-event.js" not in page.text


def test_password_reset_invalidates_outstanding_magic_links(recovery):
    client, (_, target, _, _, _) = recovery

    async def issue_link():
        async with get_session() as db:
            return await create_auth_token(db, user_id=target.id, token_type="magic_link")

    link = asyncio.run(issue_link())
    assert reset_password(client, target).status_code == 303
    client.cookies.clear()
    response = client.get(f"/auth/magic/{link.jti}", follow_redirects=False)
    assert response.status_code == 400
    assert "user_token" not in response.cookies
    fresh_link = asyncio.run(issue_link())
    assert client.get(f"/auth/magic/{fresh_link.jti}", follow_redirects=False).status_code == 303
    assert client.get("/admin/users/").status_code == 200


def test_recovered_membership_is_hidden_from_interpreter_lobby(recovery):
    from portal.auth import resolve_booth_role

    client, (_, target, event, room, _) = recovery

    async def assign():
        async with get_session() as db:
            await set_event_membership(db, user_id=target.id, event_id=event.id, role=EVENT_OWNER)

    asyncio.run(assign())
    token = old_token(target)
    client.cookies.set("user_token", token)
    assert client.get("/interpreter").context["my_booths"]
    assert reset_password(client, target).status_code == 303
    client.cookies.clear()
    client.cookies.set("user_token", token)
    assert asyncio.run(resolve_booth_role(decode_token(token), f"{event.slug}-{room.id}-en")) is None
    response = client.get("/interpreter", follow_redirects=False)
    assert response.status_code == 303 or not response.context["my_booths"]


def test_recovered_admin_query_token_cannot_open_captions(recovery):
    from portal.websockets.manager import listener_manager

    client, (_, target, _, room, _) = recovery
    token = old_token(target)
    assert reset_password(client, target).status_code == 303
    booth_id = f"recovery-test-{room.id}-en"
    with client.websocket_connect(f"/ws/captions/{booth_id}?token={token}") as socket:
        client.portal.call(listener_manager.broadcast, booth_id, {"type": "caption", "text": "private"})
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_json()
        assert exc.value.code == 4001


@pytest.mark.parametrize("revoked", [False, True])
def test_unrelated_active_account_does_not_shadow_tts_invite(recovery, revoked):
    client, (_, target, event, room, booth) = recovery

    async def prepare():
        async with get_session() as db:
            user = await get_user_by_id(db, target.id)
            user.is_admin = False
            invitation = await create_invite_token(db, booth_id=booth.id, role=INTERPRETER)
            if revoked:
                invitation.revoked_at = datetime.now(timezone.utc)
            return invitation.public_id

    participant = create_participant_token(
        booth_id=booth.id,
        role=INTERPRETER,
        event_slug=event.slug,
        room_id=room.id,
        language_code="en",
        token_id=asyncio.run(prepare()),
    )
    client.cookies.set("user_token", old_token(target))
    client.cookies.set("session_token", participant)
    if revoked:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(tts_path(room)) as ws:
                _expect_refusal(ws)
        assert exc.value.code == 4003
    else:
        with client.websocket_connect(tts_path(room)) as socket:
            broadcast(client, room)
            assert socket.receive_bytes().endswith(b"private-pcm")


def test_tts_delivery_observes_invite_revocation_despite_cached_grant(recovery):
    from portal.auth import is_invite_token_revoked
    from portal.models import InviteToken

    client, (_, _, event, room, booth) = recovery

    async def invite():
        async with get_session() as db:
            return await create_invite_token(db, booth_id=booth.id, role=INTERPRETER)

    invitation = asyncio.run(invite())
    token = create_participant_token(
        booth_id=booth.id,
        role=INTERPRETER,
        event_slug=event.slug,
        room_id=room.id,
        language_code="en",
        token_id=invitation.public_id,
    )
    with client.websocket_connect(tts_path(room) + "?token=" + token) as socket:
        broadcast(client, room)
        assert socket.receive_bytes().endswith(b"private-pcm")
        assert not asyncio.run(is_invite_token_revoked(invitation.public_id))

        async def revoke():
            async with get_session() as db:
                row = await db.get(InviteToken, invitation.token)
                row.revoked_at = datetime.now(timezone.utc)

        asyncio.run(revoke())
        broadcast(client, room)
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_bytes()
        assert exc.value.code == 4003


@pytest.mark.parametrize("cutoff_before_login", [False, True])
def test_login_snapshot_cannot_mint_valid_session_after_recovery(recovery, monkeypatch, cutoff_before_login):
    import portal.routers.auth as routes

    client, (_, target, _, _, _) = recovery
    original = routes.get_user_by_email

    async def read_before_reset(db, email):
        snapshot = await original(db, email)
        async with get_session() as reset_db:
            row = await get_user_by_id(reset_db, target.id)
            row.password_hash = "replaced-password-hash"
            row.sessions_valid_after = datetime.now(timezone.utc) - timedelta(seconds=5 if cutoff_before_login else 0)
        return snapshot

    monkeypatch.setattr(routes, "get_user_by_email", read_before_reset)
    response = client.post(
        "/login", data={"email": target.email, "password": "old-recovery-password"}, follow_redirects=False
    )
    assert response.status_code in (303, 403)
    assert client.get("/admin/users/", follow_redirects=False).status_code == 403


def test_auth_token_redemption_rejects_stale_unused_snapshot(recovery, monkeypatch):
    import portal.database as database

    _, (_, target, _, _, _) = recovery

    async def redeem_twice():
        async with get_session() as db:
            token = await create_auth_token(db, user_id=target.id, token_type="password_reset")
        async with get_session() as db:
            stale = await database.get_auth_token(db, token.jti)
        async with get_session() as db:
            await database.redeem_auth_token(db, token.jti, "password_reset")

        async def stale_read(db, jti):
            return stale

        monkeypatch.setattr(database, "get_auth_token", stale_read)
        async with get_session() as db:
            with pytest.raises(ValueError, match="already been used"):
                await database.redeem_auth_token(db, token.jti, "password_reset")

    asyncio.run(redeem_twice())


@pytest.mark.anyio
async def test_tts_subscribers_do_not_wait_for_another_authorization():
    from portal.websockets.manager import TTSConnectionManager

    sent = asyncio.Event()
    release = asyncio.Event()

    class Socket:
        async def send_bytes(self, data):
            sent.set()

    async def slow_authorizer():
        await release.wait()

    slow, fast = Socket(), Socket()
    manager = TTSConnectionManager()
    manager.add(slow, 1, "en", "recovery-test-1-en", authorize=slow_authorizer)
    manager.add(fast, 1, "en", "recovery-test-1-en")
    # Use a deterministic iteration order so the slow subscriber is checked first.
    manager._rooms[manager._get_key(1, "en", "recovery-test-1-en")] = [slow, fast]
    task = asyncio.create_task(manager.broadcast_bundle(1, "en", "recovery-test-1-en", b"pcm", "segment", 1))
    try:
        await asyncio.wait_for(sent.wait(), timeout=0.2)
    finally:
        release.set()
        await task


def test_caption_session_lookup_failure_allows_client_retry(recovery, monkeypatch):
    from sqlalchemy.exc import OperationalError

    client, (_, target, _, room, _) = recovery

    async def unavailable(payload):
        raise OperationalError("SELECT users", {}, RuntimeError("database unavailable"))

    monkeypatch.setattr(handlers, "resolve_session_user", unavailable)
    token = old_token(target)
    with client.websocket_connect(f"/ws/captions/recovery-test-{room.id}-en?token={token}") as socket:
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_json()
        assert exc.value.code == 1011


def test_tts_session_lookup_failure_allows_client_retry(recovery, monkeypatch):
    """A database error during TTS authorization closes with 1011 to allow reconnect."""
    from sqlalchemy.exc import OperationalError

    import portal.database
    from portal.auth import invalidate_token_revocation_cache

    client, (_, _, event, room, _) = recovery

    invalidate_token_revocation_cache()

    async def failing_lookup(session, key):
        raise OperationalError("SELECT invite_tokens", {}, RuntimeError("database unavailable"))

    monkeypatch.setattr(portal.database, "get_invite_token_by_public_id", failing_lookup)
    token = create_participant_token(
        booth_id=f"recovery-test-{room.id}-en",
        role="interpreter",
        event_slug="recovery-test",
        room_id=room.id,
        language_code="en",
        token_id="tok-transient-fail",
    )
    with client.websocket_connect(tts_path(room) + "?token=" + token) as socket:
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_text()
        assert exc.value.code == 1011


@pytest.mark.anyio
async def test_overlapping_tts_broadcast_cannot_send_after_authorizer_removed():
    from portal.auth import WSAuthError
    from portal.websockets.manager import TTSConnectionManager

    closing = asyncio.Event()
    release = asyncio.Event()
    frames = []

    class Socket:
        async def send_bytes(self, data):
            frames.append(data)

        async def close(self, code=1000, reason=""):
            closing.set()
            await release.wait()

    calls = 0

    async def revoked():
        nonlocal calls
        calls += 1
        call = calls
        await asyncio.sleep(0)
        if call == 1:
            raise WSAuthError("Revoked")

    manager = TTSConnectionManager()
    socket = Socket()
    manager.add(socket, 1, "en", "recovery-test-1-en", authorize=revoked)
    tasks = [
        asyncio.create_task(manager.broadcast_bundle(1, "en", "recovery-test-1-en", b"private", "segment", seq))
        for seq in (1, 2)
    ]
    try:
        await asyncio.wait_for(closing.wait(), timeout=1)
        await asyncio.sleep(0)
        assert calls == 2
        assert frames == []
    finally:
        release.set()
        await asyncio.gather(*tasks)


@pytest.mark.anyio
async def test_tts_authorization_cannot_resume_delivery_after_removal():
    from portal.websockets.manager import TTSConnectionManager

    checking = asyncio.Event()
    release = asyncio.Event()
    frames = []

    class Socket:
        async def send_bytes(self, data):
            frames.append(data)

    async def authorize():
        checking.set()
        await release.wait()

    manager = TTSConnectionManager()
    socket = Socket()
    manager.add(socket, 1, "en", "recovery-test-1-en", authorize=authorize)
    task = asyncio.create_task(manager.broadcast_bundle(1, "en", "recovery-test-1-en", b"private", "segment", 1))
    try:
        await asyncio.wait_for(checking.wait(), timeout=1)
        manager.remove(socket, 1, "en", "recovery-test-1-en")
    finally:
        release.set()
        await task
    assert frames == []


@pytest.mark.parametrize("operation", ["change", "remove"])
@pytest.mark.parametrize("auth_mode", ["cookie", "token"])
def test_caption_ws_revoked_after_password_change_and_removal(recovery, operation, auth_mode):
    from portal.websockets.manager import broadcast_transcription, listener_manager

    client, (_, target, event, room, _) = recovery

    async def protect_event():
        async with get_session() as db:
            ev = await db.get(Event, event.id)
            ev.listener_join_code = "SECRET99"

    asyncio.run(protect_event())
    booth_id = f"recovery-test-{room.id}-en"
    stale_token = old_token(target)
    listener_tok = create_listener_token(event_slug=event.slug)

    if auth_mode == "cookie":
        client.cookies.set("user_token", stale_token)
        account_path = f"/ws/captions/{booth_id}"
    else:
        account_path = f"/ws/captions/{booth_id}?token={stale_token}"

    def wait_for_listeners(expected: int, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while len(listener_manager._rooms.get(booth_id, ())) < expected:
            if time.monotonic() >= deadline:
                pytest.fail(
                    f"Expected {expected} caption listeners registered, got "
                    f"{len(listener_manager._rooms.get(booth_id, ()))}"
                )
            time.sleep(0.01)

    def recv_text_with_timeout(ws, timeout: float = 5.0) -> str:
        outcome: list[str | BaseException] = []

        def read() -> None:
            try:
                outcome.append(ws.receive_text())
            except BaseException as exc:  # handed to the test thread below
                outcome.append(exc)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(timeout)
        if not outcome:
            pytest.fail("timed out waiting for WebSocket text frame")
        result = outcome[0]
        if isinstance(result, BaseException):
            raise result
        return result

    def recv_caption(ws) -> str:
        for _ in range(3):
            msg = json.loads(recv_text_with_timeout(ws))
            if msg.get("type") == "caption":
                return msg["text"]
        pytest.fail("Expected caption message")

    with (
        client.websocket_connect(account_path) as account_ws,
        client.websocket_connect(f"/ws/captions/{booth_id}?token={listener_tok}") as listener_ws,
        client.websocket_connect(f"/ws/captions/{booth_id}?code=SECRET99") as code_ws,
    ):
        wait_for_listeners(3)
        client.portal.call(broadcast_transcription, booth_id, "First caption")
        assert recv_caption(account_ws) == "First caption"
        assert recv_caption(listener_ws) == "First caption"
        assert recv_caption(code_ws) == "First caption"

        client.cookies.set("user_token", stale_token)
        response = client.post(
            "/api/auth/remove-password" if operation == "remove" else "/api/auth/set-password",
            json={
                "password": "old-recovery-password" if operation == "remove" else "new-caption-password",
                "current_password": "old-recovery-password",
            },
            headers={"origin": "https://testserver"},
        )
        assert response.status_code == 200

        with pytest.raises(WebSocketDisconnect) as exc:
            for _ in range(3):
                recv_text_with_timeout(account_ws)
        assert exc.value.code == 4003
        assert exc.value.reason == REASON_SESSION_EXPIRED

        # Independently authorized listeners continue receiving protected captions.
        client.portal.call(broadcast_transcription, booth_id, "Second caption")
        assert recv_caption(listener_ws) == "Second caption"
        assert recv_caption(code_ws) == "Second caption"

    # Old account credential cannot reconnect.
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(account_path) as ws:
            _expect_refusal(ws)
    assert exc.value.code == 4001

    # Freshly authenticated account can connect and receive captions.
    fresh_token = create_user_token(user_id=target.id, email=target.email, is_admin=target.is_admin)
    if auth_mode == "cookie":
        client.cookies.set("user_token", fresh_token)
        fresh_path = f"/ws/captions/{booth_id}"
    else:
        client.cookies.clear()
        fresh_path = f"/ws/captions/{booth_id}?token={fresh_token}"

    with client.websocket_connect(fresh_path) as fresh_ws:
        wait_for_listeners(1)
        client.portal.call(broadcast_transcription, booth_id, "Third caption")
        assert recv_caption(fresh_ws) == "Third caption"


def test_other_worker_cutoff_refuses_next_booth_action_without_role_cache_delay(recovery, monkeypatch):
    client, (_, target, _, room, _) = recovery
    monkeypatch.setattr(handlers, "ROLE_RECHECK_INTERVAL", 3600)
    client.cookies.set("user_token", old_token(target))
    with client.websocket_connect(f"/ws/booth/recovery-test-{room.id}-en") as socket:
        socket.send_json({"type": "booth:join", "display_name": "Old session"})
        assert socket.receive_json()["type"] == "booth:joined"

        async def other_worker_commit():
            async with get_session() as db:
                (await get_user_by_id(db, target.id)).sessions_valid_after = datetime.now(timezone.utc)

        client.portal.call(other_worker_commit)
        # No local manager.close_user_sessions call and no role recheck interval elapsed.
        socket.send_json({"type": "booth:get-state"})
        with pytest.raises(WebSocketDisconnect) as exc:
            for _ in range(3):
                socket.receive_json()
        assert exc.value.code == 4003


def test_booth_chat_revoked_during_persisted_lookup_is_not_dispatched(recovery, monkeypatch):
    client, (_, target, _, room, _) = recovery
    monkeypatch.setattr(handlers, "ROLE_RECHECK_INTERVAL", 3600)
    client.cookies.set("user_token", old_token(target))
    with client.websocket_connect(f"/ws/booth/recovery-test-{room.id}-en") as socket:
        socket.send_json({"type": "booth:join", "display_name": "Old session"})
        assert socket.receive_json()["type"] == "booth:joined"

        async def revoke_during_lookup(session):
            manager.revoke_user_sessions(target.id)
            await asyncio.sleep(0)
            return True

        chat = AsyncMock()
        monkeypatch.setattr(handlers, "persisted_session_is_valid", revoke_during_lookup)
        monkeypatch.setattr(handlers, "_handle_chat", chat)
        socket.send_json({"type": "booth:chat", "body": "Must not be sent"})
        with pytest.raises(WebSocketDisconnect) as exc:
            for _ in range(4):
                socket.receive_json()
        assert exc.value.code == 4003
        chat.assert_not_awaited()


@pytest.mark.parametrize("lookup_failure,close_code", [(True, 1011), (False, 4003)])
def test_booth_join_session_check_failure_closes_socket(recovery, monkeypatch, lookup_failure, close_code):
    client, (_, target, _, room, _) = recovery
    client.cookies.set("user_token", old_token(target))
    path = f"/ws/booth/recovery-test-{room.id}-en"
    real_lookup = handlers.persisted_session_is_valid
    with client.websocket_connect(path) as socket:
        lookup = AsyncMock(
            side_effect=OperationalError("SELECT", {}, OSError("database unavailable")) if lookup_failure else None,
            return_value=False,
        )
        monkeypatch.setattr(handlers, "persisted_session_is_valid", lookup)
        join = AsyncMock()
        with monkeypatch.context() as patches:
            patches.setattr(handlers, "_handle_join", join)
            socket.send_json({"type": "booth:join", "display_name": "Retry session"})
            with pytest.raises(WebSocketDisconnect) as exc:
                socket.receive_json()
            assert exc.value.code == close_code
            join.assert_not_awaited()

    monkeypatch.setattr(handlers, "persisted_session_is_valid", real_lookup)
    with client.websocket_connect(path) as socket:
        socket.send_json({"type": "booth:join", "display_name": "Retry session"})
        assert socket.receive_json()["type"] == "booth:joined"


@pytest.mark.parametrize("token_offset", [-1, 0, 1])
def test_cutoff_during_handshake_rechecks_token_before_registration(recovery, monkeypatch, token_offset):
    client, (_, target, _, room, _) = recovery
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=1)
    payload = decode_token(create_user_token(user_id=target.id, email=target.email, is_admin=True))
    payload["iat"] = (cutoff + timedelta(microseconds=token_offset)).timestamp()
    client.cookies.set("user_token", jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256"))
    booth_id = f"recovery-test-{room.id}-en"

    async def cleanup_before_registration(booth_id):
        async with get_session() as db:
            (await get_user_by_id(db, target.id)).sessions_valid_after = cutoff
        await manager.close_user_sessions(target.id, cutoff=cutoff.replace(tzinfo=None))
        return "English"

    monkeypatch.setattr(handlers, "get_booth_language_name", cleanup_before_registration)
    # Exercise the registration guard independently of the next command's persisted check.
    monkeypatch.setattr(handlers, "persisted_session_is_valid", AsyncMock(return_value=True))
    with client.websocket_connect(f"/ws/booth/{booth_id}") as socket:
        socket.send_json({"type": "booth:join", "display_name": "Racing session"})
        if token_offset > 0:
            assert socket.receive_json()["type"] == "booth:joined"
        else:
            with pytest.raises(WebSocketDisconnect) as exc:
                socket.receive_json()
            assert exc.value.code == 4003
            assert all(session.user_id != target.id for session in manager._sessions.values())


@pytest.mark.parametrize("database_error,close_code", [(False, 4003), (True, 1011)])
def test_handshake_cutoff_refresh_handles_another_cleanup_or_lookup_failure(
    recovery, monkeypatch, database_error, close_code
):
    client, (_, target, _, room, _) = recovery
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=1)
    token_time = cutoff + timedelta(microseconds=1)
    payload = decode_token(create_user_token(user_id=target.id, email=target.email, is_admin=True))
    payload["iat"] = token_time.timestamp()
    client.cookies.set("user_token", jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256"))
    refreshes = 0

    async def refresh(db, user_id):
        nonlocal refreshes
        refreshes += 1
        if database_error:
            raise OperationalError("SELECT", {}, OSError("database unavailable"))
        user = await get_user_by_id(db, user_id)
        if refreshes == 1:
            # Another cleanup finishes after this read, requiring one more refresh.
            async with get_session() as write_db:
                (await get_user_by_id(write_db, user_id)).sessions_valid_after = token_time
            await manager.close_user_sessions(user_id, cutoff=token_time)
        return user

    async def cleanup_before_registration(booth_id):
        async with get_session() as db:
            (await get_user_by_id(db, target.id)).sessions_valid_after = cutoff
        await manager.close_user_sessions(target.id, cutoff=cutoff)
        monkeypatch.setattr(handlers, "get_user_by_id", refresh)
        return "English"

    monkeypatch.setattr(handlers, "get_booth_language_name", cleanup_before_registration)
    monkeypatch.setattr(handlers, "persisted_session_is_valid", AsyncMock(return_value=True))
    with client.websocket_connect(f"/ws/booth/recovery-test-{room.id}-en") as socket:
        socket.send_json({"type": "booth:join", "display_name": "Racing session"})
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_json()
        assert exc.value.code == close_code
    assert refreshes == (1 if database_error else 2)
    assert all(session.user_id != target.id for session in manager._sessions.values())
