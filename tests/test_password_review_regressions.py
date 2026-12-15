from __future__ import annotations

import asyncio
from datetime import timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi_app import app
from portal.auth import create_user_token, decode_token, hash_password, verify_password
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
from portal.websockets.manager import ConnectionManager, Session, persisted_session_is_valid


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
    import portal.routers.auth as routes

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
    import portal.database as database
    from portal.routers.auth import revoke_password_tokens

    uid, _ = account
    issuance_waiting = asyncio.Event()
    real_lock = database.lock_auth_user

    async def observed_lock(db, user_id):
        issuance_waiting.set()
        return await real_lock(db, user_id)

    monkeypatch.setattr(database, "lock_auth_user", observed_lock)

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
    import portal.routers.auth as routes
    import portal.websockets.manager as sockets

    uid, token = account
    if operation == "reset":
        async with get_session() as db:
            await create_auth_token(db, user_id=uid, jti="reset", token_type="password_reset")
    if failure == "socket":
        monkeypatch.setattr(
            routes.manager, "close_user_sessions", AsyncMock(side_effect=RuntimeError("cleanup failed"))
        )
    else:
        monkeypatch.setattr(
            sockets.booths, "remove_disconnected", AsyncMock(side_effect=RuntimeError("cleanup failed"))
        )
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
    import portal.websockets.manager as sockets
    from portal.booth_state import BoothRegistry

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
