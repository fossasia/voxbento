"""Who gets the floor's translations on the listener page (/ws/tts/{room}/{language}/{event}-{room}-floor).

The page itself opens for signed-in accounts and for the event's join code. The floor has no booth row,
so a role given for the event, a room or a booth has to count here without one.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from fastapi_app import app
from portal.auth import create_participant_token, create_user_token
from portal.database import (
    configure,
    create_booth,
    create_event,
    create_invite_token,
    create_room,
    create_user,
    dispose,
    get_session,
    init_db,
    set_booth_membership,
    set_event_membership,
    set_room_membership,
)
from portal.join_code_limit import _join_code_attempts
from portal.roles import EVENT_OWNER, INTERPRETER, ROOM_COORDINATOR
from portal.websockets.manager import tts_manager

CODE_COOKIE = "listener_code_summit"


@pytest.fixture
def summit(monkeypatch):
    """The event "summit" with a Spanish booth but no French one, a second event, and an account without a role."""

    @asynccontextmanager
    async def lifespan(app):
        yield

    monkeypatch.setattr(app.router, "lifespan_context", lifespan)

    async def setup():
        configure("sqlite+aiosqlite://")
        await init_db()
        async with get_session() as db:
            event = await create_event(db, slug="summit", display_name="Summit")
            event.listener_join_code = "JOIN42"
            room = await create_room(db, event_id=event.id, display_name="Main Hall")
            booth = await create_booth(
                db, event_id=event.id, room_id=room.id, language_code="es", language_name="Spanish"
            )
            other_event = await create_event(db, slug="meetup", display_name="Meetup")
            user = await create_user(db, email="mira@example.com", display_name="Mira", email_verified=True)
        return SimpleNamespace(event=event, room=room, booth=booth, other_event=other_event, user=user)

    _join_code_attempts.clear()
    rows = asyncio.run(setup())
    with TestClient(app, base_url="https://testserver") as client:
        yield client, rows
    asyncio.run(dispose())
    _join_code_attempts.clear()


def french_feed(client: TestClient, room_id: int) -> str | int:
    """What a listener who picks French gets: the translation, or the code the feed closes with.

    Access is checked when connecting and again before the first bundle.
    """
    booth_id = f"summit-{room_id}-floor"
    with client.websocket_connect(f"/ws/tts/{room_id}/fr/{booth_id}") as feed:
        client.portal.call(
            tts_manager.broadcast_bundle, room_id, "fr", booth_id, b"", "segment-1", 1, "Hello", "Bonjour"
        )
        try:
            return "Bonjour" if b"Bonjour" in feed.receive_bytes() else "something else"
        except WebSocketDisconnect as closed:
            return closed.code


def sign_in(client: TestClient, user) -> None:
    client.cookies.set("user_token", create_user_token(user_id=user.id, email=user.email))


async def give_role(rows, role: str) -> None:
    async with get_session() as db:
        if role == "event owner":
            await set_event_membership(db, user_id=rows.user.id, event_id=rows.event.id, role=EVENT_OWNER)
        elif role == "coordinator of the room":
            await set_room_membership(db, user_id=rows.user.id, room_id=rows.room.id, role=ROOM_COORDINATOR)
        elif role == "coordinator of another room":
            side_hall = await create_room(db, event_id=rows.event.id, display_name="Side Hall")
            await set_room_membership(db, user_id=rows.user.id, room_id=side_hall.id, role=ROOM_COORDINATOR)
        elif role == "interpreter of the Spanish booth":
            await set_booth_membership(db, user_id=rows.user.id, booth_id=rows.booth.id, role=INTERPRETER)
        elif role == "owner of another event":
            await set_event_membership(db, user_id=rows.user.id, event_id=rows.other_event.id, role=EVENT_OWNER)


async def redeem_invite(client: TestClient, rows, invite: str) -> None:
    async with get_session() as db:
        event = rows.other_event if invite == "another event" else rows.event
        room = rows.room
        if invite in ("another event", "another room"):
            room = await create_room(db, event_id=event.id, display_name="Side Hall")
        code, name = ("de", "German") if invite == "another language" else ("fr", "French")
        booth = await create_booth(db, event_id=event.id, room_id=room.id, language_code=code, language_name=name)
        token = await create_invite_token(db, booth_id=booth.id, role=INTERPRETER)
        if invite == "revoked":
            token.revoked_at = datetime.now(timezone.utc)
    client.cookies.set(
        "session_token",
        create_participant_token(
            booth_id=booth.id,
            role=INTERPRETER,
            event_slug=event.slug,
            room_id=room.id,
            language_code=code,
            token_id=token.public_id,
        ),
    )


@pytest.mark.parametrize(
    "role",
    ["event owner", "coordinator of the room", "coordinator of another room", "interpreter of the Spanish booth"],
)
def test_an_account_with_a_role_in_the_event_gets_translations(summit, role):
    client, rows = summit
    asyncio.run(give_role(rows, role))
    sign_in(client, rows.user)
    assert french_feed(client, rows.room.id) == "Bonjour"


@pytest.mark.parametrize("role", ["none", "owner of another event"])
def test_an_account_without_a_role_in_the_event_needs_the_join_code(summit, role):
    client, rows = summit
    asyncio.run(give_role(rows, role))
    sign_in(client, rows.user)
    assert french_feed(client, rows.room.id) == 4003
    client.cookies.set(CODE_COOKIE, "WRONG1")
    assert french_feed(client, rows.room.id) == 4003
    client.cookies.set(CODE_COOKIE, "JOIN42")
    assert french_feed(client, rows.room.id) == "Bonjour"


@pytest.mark.parametrize("invite", ["another language", "another room", "another event", "revoked"])
def test_an_invite_without_access_does_not_block_the_join_code(summit, invite):
    client, rows = summit
    asyncio.run(redeem_invite(client, rows, invite))
    assert french_feed(client, rows.room.id) == 4003
    client.cookies.set(CODE_COOKIE, "WRONG1")
    assert french_feed(client, rows.room.id) == 4003
    client.cookies.set(CODE_COOKIE, "JOIN42")
    assert french_feed(client, rows.room.id) == "Bonjour"


def test_an_invite_for_the_language_gets_translations(summit):
    client, rows = summit
    asyncio.run(redeem_invite(client, rows, "this language"))
    assert french_feed(client, rows.room.id) == "Bonjour"
