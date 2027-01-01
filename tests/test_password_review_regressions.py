from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta, timezone
from unittest.mock import AsyncMock

import anyio
import pytest
from fastapi import WebSocketDisconnect
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

import portal.database as database_module
import portal.routers.auth as routes
import portal.websockets.handlers as handlers
import portal.websockets.manager as sockets
from fastapi_app import app
from portal.auth import create_user_token, decode_token, hash_password, verify_password
from portal.booth_state import BoothRegistry
from portal.database import (
    configure,
    create_auth_token,
    create_user,
    dispose,
    get_auth_token,
    get_session,
    get_user_by_id,
    init_db,
    lock_auth_user,
    redeem_auth_token,
)
from portal.models import utc_now
from portal.roles import INTERPRETER
from portal.routers.auth import revoke_password_tokens
from portal.websockets.manager import (
    ConnectionManager,
    ListenerConnectionManager,
    Session,
    TTSConnectionManager,
    persisted_session_is_valid,
)


@pytest.mark.anyio
@pytest.mark.parametrize("listener_count", [0, 1, 10, 100, 1000])
async def test_broadcast_cutoff_query_count_is_constant(listener_count):
    worker = ConnectionManager()
    recipients = []
    async with get_session() as db:
        for index in range(listener_count):
            user = await create_user(db, email=f"batch{index}@example.org", display_name="Batch")
            token = create_user_token(user_id=user.id, email=user.email)
            for _ in range(2):
                socket = Socket()
                worker.add(socket, socket_session(user.id, token))
                recipients.append(socket)
    anonymous = Socket()
    worker.add(anonymous, Session("test-1-en", None, "en", "test/1/en"))
    invite = Socket()
    worker.add(invite, Session("test-1-en", None, "en", "test/1/en", granted_role=INTERPRETER))
    statements = []

    def count_queries(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = database_module._get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", count_queries)
    try:
        await worker.broadcast("test-1-en", {"type": "booth:state"})
    finally:
        event.remove(engine, "before_cursor_execute", count_queries)
    assert len(statements) == (1 if listener_count else 0)
    if listener_count:
        assert " IN (" in statements[0]
    assert all(len(socket.sent) == 1 for socket in recipients)
    assert anonymous.sent == []
    assert len(invite.sent) == 1


@pytest.fixture(autouse=True)
async def database(tmp_path):
    configure(f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}")
    await init_db()
    yield
    await dispose()


@pytest.fixture
async def account():
    async with get_session() as db:
        user = await create_user(
            db,
            email="review@example.org",
            display_name="Review",
            password_hash=hash_password("old-password"),
            email_verified=True,
        )
    token = create_user_token(user_id=user.id, email=user.email)
    return user.id, token


def client(token):
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
        headers={"origin": "https://test"},
        cookies={"user_token": token},
    )


async def mutate(http, operation):
    if operation == "reset":
        return await http.post("/auth/reset/reset", data={"password": "new-password"})
    if operation == "remove":
        return await http.post("/api/auth/remove-password", json={"password": "old-password"})
    return await http.post(
        "/api/auth/set-password", json={"current_password": "old-password", "password": "new-password"}
    )


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["change", "remove", "reset"])
async def test_password_operations_revoke_all_recovery_links(account, operation):
    uid, token = account
    async with get_session() as db:
        for jti, purpose in (("magic", "magic_link"), ("reset", "password_reset"), ("other-reset", "password_reset")):
            await create_auth_token(db, user_id=uid, jti=jti, token_type=purpose)
    async with client(token) as http:
        result = await mutate(http, operation)
        assert result.status_code == (303 if operation == "reset" else 200)
        assert (await http.get("/auth/magic/magic")).status_code == 400
        assert (await http.post("/auth/reset/other-reset", data={"password": "attacker-password"})).status_code == 400
    async with get_session() as db:
        for jti in ("magic", "reset", "other-reset"):
            assert (await get_auth_token(db, jti)).is_used
        user = await get_user_by_id(db, uid)
        assert (
            user.password_hash is None if operation == "remove" else verify_password("new-password", user.password_hash)
        )


@pytest.mark.anyio
@pytest.mark.parametrize("second", ["change", "remove"])
async def test_overlapping_password_mutations_only_one_succeeds(account, monkeypatch, second):
    uid, token = account
    arrived = 0
    both = asyncio.Event()
    real_lock = routes.lock_auth_user

    async def synchronized_lock(db, user_id):
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 5)
        return await real_lock(db, user_id)

    monkeypatch.setattr(routes, "lock_auth_user", synchronized_lock)
    async with client(token) as first, client(token) as other:
        responses = await asyncio.gather(mutate(first, "change"), mutate(other, second))
    assert sorted(r.status_code for r in responses) == [200, 403]


@pytest.mark.anyio
@pytest.mark.parametrize("purpose", ["magic_link", "password_reset"])
@pytest.mark.parametrize("issuance_first", [True, False])
async def test_token_issuance_and_password_change_are_serialized(account, monkeypatch, purpose, issuance_first):
    uid, _ = account
    issuance_waiting = asyncio.Event()
    real_lock = database_module.lock_auth_user

    async def observed_lock(db, user_id):
        issuance_waiting.set()
        return await real_lock(db, user_id)

    monkeypatch.setattr(database_module, "lock_auth_user", observed_lock)

    async def issue():
        async with get_session() as db:
            return await create_auth_token(db, user_id=uid, jti="racing", token_type=purpose)

    if issuance_first:
        await issue()
        async with get_session() as db:
            user = await lock_auth_user(db, uid)
            user.sessions_valid_after = utc_now()
            await revoke_password_tokens(db, uid)
    else:
        async with get_session() as db:
            user = await lock_auth_user(db, uid)
            pending = asyncio.create_task(issue())
            await asyncio.wait_for(issuance_waiting.wait(), 5)
            # Give the issuer a chance to actually wait on the separate connection.
            await asyncio.sleep(0.02)
            user.sessions_valid_after = utc_now()
            await revoke_password_tokens(db, uid)
        await asyncio.wait_for(pending, 5)
    async with get_session() as db:
        with pytest.raises(ValueError):
            await redeem_auth_token(db, "racing", purpose)
    # Links requested after the change remain usable.
    async with get_session() as db:
        await create_auth_token(db, user_id=uid, jti="fresh", token_type=purpose)
    async with get_session() as db:
        assert await redeem_auth_token(db, "fresh", purpose)


@pytest.mark.anyio
@pytest.mark.parametrize("purpose", ["magic_link", "password_reset"])
async def test_redemption_checks_persisted_cutoff_even_without_revocation_sweep(account, purpose):
    uid, _ = account
    async with get_session() as db:
        await create_auth_token(db, user_id=uid, jti="stale", token_type=purpose)
    async with get_session() as db:
        (await get_user_by_id(db, uid)).sessions_valid_after = utc_now()
    async with get_session() as db:
        with pytest.raises(ValueError, match="predates"):
            await redeem_auth_token(db, "stale", purpose)


class Socket:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def send_text(self, message):
        self.sent.append(message)

    async def close(self, **kwargs):
        self.closed = True


def socket_session(uid, token, issued_at=None):
    payload = decode_token(token)
    return Session(
        booth_id="test-1-en",
        participant_id=None,
        language="en",
        channel_id="test/1/en",
        granted_role=INTERPRETER,
        user_id=uid,
        auth_payload=payload,
        issued_at=issued_at or utc_now(),
    )


@pytest.mark.anyio
async def test_other_worker_broadcast_checks_cutoff_despite_warm_membership_cache(account):
    uid, token = account
    other_worker = ConnectionManager(cache_ttl_seconds=3600)
    other_worker.set_membership_checker(AsyncMock(return_value={uid}))
    socket = Socket()
    session = socket_session(uid, token)
    other_worker.add(socket, session)
    await other_worker.broadcast(session.booth_id, {"type": "booth:state"})
    assert len(socket.sent) == 1
    async with get_session() as db:
        (await get_user_by_id(db, uid)).sessions_valid_after = utc_now()
    assert not await persisted_session_is_valid(session)
    await other_worker.broadcast(session.booth_id, {"type": "booth:state"})
    assert len(socket.sent) == 1
    assert session.revoked
    await asyncio.sleep(0.01)


@pytest.mark.anyio
async def test_cleanup_only_closes_sessions_issued_at_or_before_cutoff(account):
    uid, token = account
    worker = ConnectionManager()
    cutoff = utc_now()
    sockets = [Socket(), Socket(), Socket()]
    sessions = [socket_session(uid, token, cutoff + timedelta(seconds=offset)) for offset in (-1, 0, 1)]
    for socket, session in zip(sockets, sessions):
        worker.add(socket, session)
    before = worker.revocation_epoch(uid, "test-1-en")
    await worker.close_user_sessions(uid, cutoff=cutoff.replace(tzinfo=None))
    assert [socket.closed for socket in sockets] == [True, True, False]
    assert not sessions[2].revoked
    assert worker.revocation_epoch(uid, "test-1-en") == before


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["change", "remove", "reset"])
@pytest.mark.parametrize("failure", ["socket", "retained"])
async def test_committed_password_success_survives_cleanup_failure(account, monkeypatch, caplog, operation, failure):
    uid, token = account
    if operation == "reset":
        async with get_session() as db:
            await create_auth_token(db, user_id=uid, jti="reset", token_type="password_reset")
    if failure == "socket":
        monkeypatch.setattr(routes.manager, "close_user_sessions", AsyncMock(side_effect=OSError("cleanup failed")))
    else:
        monkeypatch.setattr(sockets.booths, "remove_disconnected", AsyncMock(side_effect=OSError("cleanup failed")))
    async with client(token) as http:
        result = await mutate(http, operation)
    assert result.status_code == (303 if operation == "reset" else 200)
    assert "Failed to clean up sessions after password operation" in caplog.text
    async with get_session() as db:
        user = await get_user_by_id(db, uid)
        assert user.sessions_valid_after is not None
        assert (
            user.password_hash is None if operation == "remove" else verify_password("new-password", user.password_hash)
        )


@pytest.mark.anyio
@pytest.mark.parametrize("operation,notice", [("change", "password_changed"), ("remove", "password_removed")])
async def test_success_notification_survives_invalidated_cookie(account, operation, notice):
    _, token = account
    async with client(token) as http:
        assert (await mutate(http, operation)).status_code == 200
        page = await http.get(f"/login?success={notice}", follow_redirects=True)
        assert page.status_code == 200
        assert "Your password was" in page.text
        assert "Please sign in again." in page.text
        invalid = await http.get("/login?success=arbitrary-injected-notice")
        assert "arbitrary-injected-notice" not in invalid.text


@pytest.mark.anyio
async def test_cutoff_cleanup_preserves_new_retained_participant(account, monkeypatch):
    uid, _ = account
    registry = BoothRegistry()
    monkeypatch.setattr(sockets, "booths", registry)
    cutoff = utc_now()
    old, _ = await registry.join_participant(
        "test-1-en", "Old", INTERPRETER, "en", "test/1/en", user_id=uid, connection_id="old", auth_issued_at=cutoff
    )
    new, _ = await registry.join_participant(
        "test-1-en",
        "New",
        INTERPRETER,
        "en",
        "test/1/en",
        user_id=uid,
        connection_id="new",
        auth_issued_at=cutoff + timedelta(seconds=1),
    )
    await registry.disconnect_participant("test-1-en", old.participant_id, "old")
    await registry.disconnect_participant("test-1-en", new.participant_id, "new")
    await ConnectionManager().close_user_sessions(uid, cutoff=cutoff)
    state = await registry.get_booth("test-1-en")
    assert [p["participant_id"] for p in state["participants"]] == [new.participant_id]


@pytest.mark.anyio
async def test_cleanup_does_not_hide_programming_errors(account, monkeypatch):
    uid, _ = account
    monkeypatch.setattr(routes.manager, "close_user_sessions", AsyncMock(side_effect=TypeError("bug")))
    async with get_session() as db:
        user = await get_user_by_id(db, uid)
    with pytest.raises(TypeError, match="bug"):
        await routes.cleanup_password_sessions(user)


@pytest.mark.anyio
async def test_broadcast_fetches_user_once_but_validates_each_payload(account, monkeypatch):
    uid, token = account
    worker = ConnectionManager()
    old_socket, new_socket = Socket(), Socket()
    old_session = socket_session(uid, token)
    async with get_session() as db:
        (await get_user_by_id(db, uid)).sessions_valid_after = utc_now()
    fresh_token = create_user_token(user_id=uid, email="review@example.org")
    worker.add(old_socket, old_session)
    worker.add(new_socket, socket_session(uid, fresh_token))
    lookup = AsyncMock(wraps=sockets.get_session_users)
    monkeypatch.setattr(sockets, "get_session_users", lookup)
    await worker.broadcast(old_session.booth_id, {"type": "booth:state"})
    assert lookup.await_count == 1
    assert old_socket.sent == []
    assert len(new_socket.sent) == 1
    await worker.broadcast(old_session.booth_id, {"type": "booth:state"})
    assert lookup.await_count == 2
    assert len(new_socket.sent) == 2
    await asyncio.sleep(0)


@pytest.mark.anyio
async def test_broadcast_withholds_authenticated_delivery_when_lookup_fails(account, monkeypatch):
    uid, token = account
    worker = ConnectionManager()
    socket = Socket()
    session = socket_session(uid, token)
    worker.add(socket, session)
    other_socket = Socket()
    other_session = socket_session(uid + 1, token)
    worker.add(other_socket, other_session)
    invite_socket = Socket()
    worker.add(invite_socket, Session("test-1-en", None, "en", "test/1/en", granted_role=INTERPRETER))
    anonymous = Socket()
    worker.add(anonymous, Session("test-1-en", None, "en", "test/1/en"))
    monkeypatch.setattr(
        sockets, "get_session_users", AsyncMock(side_effect=OperationalError("SELECT", {}, OSError("offline")))
    )
    await worker.broadcast(session.booth_id, {"type": "booth:state"})
    assert socket.sent == []
    assert not session.revoked
    assert other_socket.sent == []
    assert not other_session.revoked
    assert len(invite_socket.sent) == 1
    assert anonymous.sent == []


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["revoke", "remove", "replace"])
async def test_broadcast_skips_sessions_changed_during_lookup(account, monkeypatch, change):
    uid, token = account
    worker = ConnectionManager()
    socket = Socket()
    session = socket_session(uid, token)
    worker.add(socket, session)
    real_lookup = sockets.get_session_users

    async def lookup(db, user_id):
        user = await real_lookup(db, user_id)
        if change == "revoke":
            worker.revoke_session(socket)
        elif change == "remove":
            worker.remove(socket)
        else:
            worker.add(socket, socket_session(uid, token))
        return user

    monkeypatch.setattr(sockets, "get_session_users", lookup)
    await worker.broadcast(session.booth_id, {"type": "booth:chat"})
    assert socket.sent == []


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["revoke", "remove", "replace"])
async def test_broadcast_rechecks_previously_validated_recipients_before_send(account, change):
    uid, token = account
    worker = ConnectionManager()
    recipients = [Socket(), Socket(), Socket()]
    sent = []

    async def send_and_change_remaining(message):
        sent.append(message)
        for socket in recipients:
            if change == "revoke":
                worker.revoke_session(socket)
            elif change == "remove":
                worker.remove(socket)
            else:
                worker.add(socket, socket_session(uid, token))
        await asyncio.sleep(0)

    for socket in recipients:
        socket.send_text = send_and_change_remaining
        worker.add(socket, socket_session(uid, token))
    await worker.broadcast("test-1-en", {"type": "booth:chat"})
    assert len(sent) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["message", "broadcast"])
async def test_socket_cancellation_finishes_authorization_transaction(account, monkeypatch, operation):
    uid, token = account
    session = socket_session(uid, token)
    worker = ConnectionManager()
    worker.add(Socket(), session)
    completed = []

    @asynccontextmanager
    async def transaction():
        async with get_session() as db:
            yield db
        completed.append("closed")

    async def lookup(db, user_id):
        user = await (
            get_user_by_id(db, user_id) if operation == "message" else database_module.get_session_users(db, user_id)
        )
        scope.cancel()
        await anyio.sleep(0)
        completed.append("read")
        return user

    monkeypatch.setattr(sockets, "get_session", transaction)
    monkeypatch.setattr(sockets, "get_user_by_id" if operation == "message" else "get_session_users", lookup)
    with anyio.CancelScope() as scope:
        if operation == "message":
            assert await persisted_session_is_valid(session)
        else:
            await worker.broadcast(session.booth_id, {"type": "booth:state"})

    assert completed == ["read", "closed"]
    assert not session.revoked


@pytest.mark.anyio
async def test_cancelled_booth_socket_finishes_disconnect_cleanup(monkeypatch):
    completed = []

    async def disconnect():
        scope.cancel()
        raise WebSocketDisconnect(code=1000)

    async def release(session, *, immediate):
        await anyio.sleep(0)
        completed.append("released")

    socket = AsyncMock()
    socket.receive_text.side_effect = disconnect
    monkeypatch.setattr(handlers, "resolve_ws_auth", AsyncMock(return_value={}))
    monkeypatch.setattr(handlers, "resolve_booth_role", AsyncMock(return_value=None))
    monkeypatch.setattr(handlers, "get_booth_language_name", AsyncMock(return_value="English"))
    monkeypatch.setattr(handlers, "release_participant", release)
    with anyio.CancelScope() as scope:
        await handlers.ws_booth(socket, "test-1-en")

    assert completed == ["released"]


@pytest.mark.anyio
@pytest.mark.parametrize("aware", [False, True])
async def test_broadcast_batch_preserves_cutoff_boundaries_and_missing_users(account, aware):
    uid, token = account
    cutoff = utc_now()
    async with get_session() as db:
        (await get_user_by_id(db, uid)).sessions_valid_after = cutoff if aware else cutoff.replace(tzinfo=None)
        null_user = await create_user(db, email="null@example.org", display_name="Null cutoff")
        inactive = await create_user(db, email="inactive@example.org", display_name="Inactive")
        inactive.is_active = False
    worker = ConnectionManager()
    recipients = []
    sessions = []
    for offset in (-1, 0, 1):
        session = socket_session(uid, token)
        session.auth_payload.pop("session_version", None)
        session.auth_payload["iat"] = (cutoff + timedelta(seconds=offset)).timestamp()
        recipients.append(Socket())
        sessions.append(session)
    for user_id in (null_user.id, inactive.id, inactive.id + 1000):
        session = socket_session(user_id, token)
        session.auth_payload.pop("session_version", None)
        recipients.append(Socket())
        sessions.append(session)
    for socket, session in zip(recipients, sessions):
        worker.add(socket, session)
    await worker.broadcast("test-1-en", {"type": "booth:state"})
    assert [bool(socket.sent) for socket in recipients] == [False, False, True, True, False, False]
    assert [session.revoked for session in sessions] == [True, True, False, False, True, True]
    await asyncio.sleep(0.01)
    assert [socket.closed for socket in recipients] == [True, True, False, False, True, True]


@pytest.mark.anyio
async def test_listener_broadcast_revokes_other_worker_account_socket_and_preserves_independent_listeners(account):
    uid, token = account
    cutoff = utc_now()
    stale_payload = decode_token(token)
    stale_payload.pop("session_version", None)
    stale_payload["iat"] = (cutoff - timedelta(seconds=5)).timestamp()
    fresh_payload = decode_token(token)
    fresh_payload.pop("session_version", None)
    fresh_payload["iat"] = (cutoff + timedelta(seconds=5)).timestamp()

    async with get_session() as db:
        (await get_user_by_id(db, uid)).sessions_valid_after = cutoff

    listeners = ListenerConnectionManager()
    stale_ws = Socket()
    fresh_ws = Socket()
    independent_ws = Socket()
    listeners.add(stale_ws, "test-1-en", user_id=uid, auth_payload=stale_payload)
    listeners.add(fresh_ws, "test-1-en", user_id=uid, auth_payload=fresh_payload)
    listeners.add(independent_ws, "test-1-en")

    await listeners.broadcast("test-1-en", {"type": "caption", "text": "Protected caption"})
    await asyncio.sleep(0.01)

    assert stale_ws.sent == []
    assert stale_ws.closed is True
    assert len(fresh_ws.sent) == 1
    assert fresh_ws.closed is False
    assert len(independent_ws.sent) == 1
    assert independent_ws.closed is False


@pytest.mark.anyio
async def test_listener_broadcast_fails_closed_for_account_sockets_on_db_error(account, monkeypatch):
    uid, token = account
    listeners = ListenerConnectionManager()
    account_ws = Socket()
    independent_ws = Socket()
    listeners.add(account_ws, "test-1-en", user_id=uid, auth_payload=decode_token(token))
    listeners.add(independent_ws, "test-1-en")

    monkeypatch.setattr(
        sockets,
        "get_session_users",
        AsyncMock(side_effect=OperationalError("select", {}, Exception("db down"))),
    )

    await listeners.broadcast("test-1-en", {"type": "caption", "text": "Protected caption"})
    assert account_ws.sent == []
    assert len(independent_ws.sent) == 1


@pytest.mark.anyio
async def test_listener_cleanup_preserves_newly_authenticated_caption_session(account):
    uid, token = account
    cutoff = utc_now()
    stale_payload = decode_token(token)
    stale_payload["iat"] = (cutoff - timedelta(seconds=5)).timestamp()
    fresh_payload = decode_token(token)
    fresh_payload["iat"] = (cutoff + timedelta(seconds=5)).timestamp()

    listeners = ListenerConnectionManager()
    stale_ws = Socket()
    fresh_ws = Socket()
    listeners.add(stale_ws, "test-1-en", user_id=uid, auth_payload=stale_payload)
    listeners.add(fresh_ws, "test-1-en", user_id=uid, auth_payload=fresh_payload)

    await listeners.close_user_sessions(uid, cutoff=cutoff)
    assert stale_ws.closed is True
    assert fresh_ws.closed is False


@pytest.mark.anyio
async def test_tts_cleanup_closes_stale_user_sessions_and_preserves_fresh_and_independent(account):
    uid, token = account
    cutoff = utc_now()
    stale_payload = decode_token(token)
    stale_payload["iat"] = (cutoff - timedelta(seconds=5)).timestamp()
    fresh_payload = decode_token(token)
    fresh_payload["iat"] = (cutoff + timedelta(seconds=5)).timestamp()
    other_payload = decode_token(create_user_token(user_id=uid + 1, email="other@example.org"))
    other_payload["iat"] = (cutoff - timedelta(seconds=5)).timestamp()

    tts = TTSConnectionManager()
    stale_ws = Socket()
    fresh_ws = Socket()
    other_ws = Socket()
    public_ws = Socket()
    tts.add(stale_ws, 1, "en", "test-1-en", user_id=uid, auth_payload=stale_payload)
    tts.add(fresh_ws, 1, "en", "test-1-en", user_id=uid, auth_payload=fresh_payload)
    tts.add(other_ws, 1, "en", "test-1-en", user_id=uid + 1, auth_payload=other_payload)
    tts.add(public_ws, 1, "en", "test-1-en")

    await tts.close_user_sessions(uid, cutoff=cutoff)
    assert stale_ws.closed is True
    assert tts.get_user_session(stale_ws) is None
    assert fresh_ws.closed is False
    assert other_ws.closed is False
    assert public_ws.closed is False
    assert tts.has_listeners(1, "en", "test-1-en") is True
