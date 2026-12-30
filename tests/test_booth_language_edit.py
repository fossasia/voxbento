"""A booth's language code can't change while it is in use (#1312); its transcript keeps its language (#1366)."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from fastapi_app import app
from portal.auth import create_user_token
from portal.booth_identity import make_booth_id, make_mediamtx_path, parse_booth_id
from portal.database import configure, create_booth, create_event, create_room, dispose, get_session, init_db
from portal.globals import booths
from portal.models import DBBooth, Event, Room, TranscriptSegment, TranscriptTranslation, User
from portal.roles import INTERPRETER
from portal.routers import admin
from portal.transcription.worker import active_workers

# These tests are not about CSRF; their requests carry the token a real page would send.
pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("auto_csrf")]

ORIGIN = {"origin": "http://test"}
IN_USE = (
    "Someone is in this booth, it is on air or its captions are running. "
    "Change its language code once everyone has left, it is off air and captions are stopped."
)


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    for booth_id in booths.booth_ids():
        await booths.remove_booth(*parse_booth_id(booth_id))
    await booths.take_changes()
    active_workers.clear()
    await dispose()


@pytest.fixture
async def booth():
    async with get_session() as s:
        owner = User(email="owner@example.com", display_name="Owner", is_admin=True, email_verified=True)
        event_owner = User(email="event-owner@example.com", display_name="Event owner", email_verified=True)
        s.add_all([owner, event_owner])
        await s.flush()
        event = await create_event(s, slug="conf", display_name="Conf", owner_user_id=event_owner.id)
        room = await create_room(s, event_id=event.id, display_name="Hall")
        row = await create_booth(s, event_id=event.id, room_id=room.id, language_code="es", language_name="Spanish")
        ids = {"event": event.id, "room": room.id, "booth": row.id}
    return {
        **ids,
        "booth_id": make_booth_id("conf", ids["room"], "es"),
        "channel": make_mediamtx_path("conf", ids["room"], "es"),
        "url": f"/admin/events/{ids['event']}/rooms/{ids['room']}/booths/{ids['booth']}/edit",
        "cookies": {"user_token": create_user_token(user_id=owner.id, email=owner.email, is_admin=True)},
        "owner_cookies": {"user_token": create_user_token(user_id=event_owner.id, email=event_owner.email)},
    }


async def _edit(booth, data, url=None, cookies=None, **headers):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.post(
            url or booth["url"],
            data=data,
            headers={**ORIGIN, **headers},
            cookies=cookies or booth["cookies"],
            follow_redirects=False,
        )


async def _saved(booth) -> tuple[str, str]:
    async with get_session() as s:
        row = await s.get(DBBooth, booth["booth"])
        return row.language_code, row.language_name


async def _join(booth) -> str:
    participant, _ = await booths.join_participant(
        booth["booth_id"],
        "Ana",
        INTERPRETER,
        "es",
        booth["channel"],
        room_id=booth["room"],
        joined_by="ana",
        connection_id="socket-1",
    )
    return participant.participant_id


async def test_code_is_kept_while_an_interpreter_is_in_the_booth(booth):
    await _join(booth)
    resp = await _edit(booth, {"language_code": "de", "language_name": "German"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == IN_USE
    assert await _saved(booth) == ("es", "Spanish")  # nothing from the refused form is saved
    assert len(booths.get_booth_sync(booth["booth_id"]).participants) == 1

    # The name can still change, also when the code is sent again in another case.
    renamed = await _edit(booth, {"language_code": "ES", "language_name": "Español"})
    assert renamed.status_code == 303
    assert await _saved(booth) == ("es", "Español")
    # An invalid code is refused for being invalid, before anything else.
    assert (await _edit(booth, {"language_code": "xx"})).status_code == 400
    assert len(booths.get_booth_sync(booth["booth_id"]).participants) == 1


async def test_code_is_kept_while_an_interpreter_is_reconnecting(booth):
    participant_id = await _join(booth)
    # The socket dropped; the participant is kept for the reconnect grace.
    assert await booths.disconnect_participant(booth["booth_id"], participant_id, "socket-1") is not None
    resp = await _edit(booth, {"language_code": "de"})
    assert resp.status_code == 409
    assert await _saved(booth) == ("es", "Spanish")


async def test_code_is_kept_while_the_booth_is_on_air(booth):
    await booths.set_broadcast_unlocked(booth["booth_id"], True, "es", booth["channel"])
    resp = await _edit(booth, {"language_code": "de"})
    assert resp.status_code == 409
    assert await _saved(booth) == ("es", "Spanish")
    assert booths.get_booth_sync(booth["booth_id"]).broadcast_unlocked


async def test_code_is_kept_while_captions_are_running(booth):
    active_workers[booth["booth_id"]] = object()
    resp = await _edit(booth, {"language_code": "de"})
    assert resp.status_code == 409
    assert await _saved(booth) == ("es", "Spanish")


async def test_the_booth_page_says_why(booth):
    await _join(booth)
    resp = await _edit(booth, {"language_code": "de"}, accept="text/html")
    assert resp.status_code == 409
    assert IN_USE in resp.text


async def test_an_event_owner_editing_from_the_workspace_is_refused_too(booth):
    await _join(booth)
    url = booth["url"].replace("/admin/", "/workspace/", 1)
    resp = await _edit(booth, {"language_code": "de"}, url=url, cookies=booth["owner_cookies"])
    assert resp.status_code == 409
    assert resp.json()["detail"] == IN_USE
    assert await _saved(booth) == ("es", "Spanish")


async def test_code_changes_once_everyone_has_left(booth):
    participant_id = await _join(booth)
    await booths.add_chat_message(booth["booth_id"], participant_id, "old note", "es", booth["channel"])
    await booths.leave_participant(booth["booth_id"], participant_id, "es", booth["channel"])
    resp = await _edit(booth, {"language_code": "de", "language_name": "German"})
    assert resp.status_code == 303
    assert await _saved(booth) == ("de", "German")
    # The old code's leftover chat goes with it, so a booth added later with that code starts empty.
    assert booths.get_booth_sync(booth["booth_id"]) is None

    # Nobody has opened it as German: it renames again and no state appears under either code.
    resp = await _edit(booth, {"language_code": "fr"})
    assert resp.status_code == 303
    assert (await _saved(booth))[0] == "fr"
    for code in ("de", "fr"):
        assert booths.get_booth_sync(make_booth_id("conf", booth["room"], code)) is None


async def test_someone_joining_during_the_save_keeps_the_old_booth(booth, monkeypatch):
    participant_id = await _join(booth)
    await booths.leave_participant(booth["booth_id"], participant_id, "es", booth["channel"])
    # Empty when checked, then someone joins before the save finishes.
    monkeypatch.setattr(admin, "_booth_in_use", Mock(side_effect=[False, True]))
    resp = await _edit(booth, {"language_code": "de"})
    assert resp.status_code == 303
    assert booths.get_booth_sync(booth["booth_id"]) is not None


async def test_code_change_on_a_deleted_event_is_not_found(booth):
    async with get_session() as s:
        event = await s.get(Event, booth["event"])
        event.deleted_at = datetime.now(timezone.utc)
    resp = await _edit(booth, {"language_code": "de"})
    assert resp.status_code == 404
    assert (await _saved(booth))[0] == "es"


async def _record(booth, language_code: str, text: str) -> int:
    async with get_session() as s:
        segment = TranscriptSegment(
            room_id=booth["room"], booth_id=booth["booth"], language_code=language_code, text=text
        )
        s.add(segment)
        await s.flush()
        s.add(TranscriptTranslation(segment_id=segment.id, language_code="en", text=f"en: {text}"))
        return segment.id


async def _segments(booth) -> list[tuple[int | None, str, str, int]]:
    """Every segment in the room as (booth_id, language, text, translation count)."""
    async with get_session() as s:
        rows = []
        for segment in await s.scalars(select(TranscriptSegment).order_by(TranscriptSegment.id)):
            translations = (
                await s.scalars(select(TranscriptTranslation).where(TranscriptTranslation.segment_id == segment.id))
            ).all()
            rows.append((segment.booth_id, segment.language_code, segment.text, len(translations)))
        return rows


async def _transcript(booth, language_code: str) -> list[str]:
    url = f"/api/admin/events/{booth['event']}/rooms/{booth['room']}/transcripts/{language_code}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get(url, cookies=booth["cookies"])
    assert resp.status_code == 200
    return [row["text"] for row in resp.json()]


async def test_changing_the_code_keeps_the_transcript_under_its_old_language(booth):
    await _record(booth, "es", "Día 1: buenos días.")
    resp = await _edit(booth, {"language_code": "de", "language_name": "German"})
    assert resp.status_code == 303
    assert await _saved(booth) == ("de", "German")
    # Unlinked from the relabelled booth in the same save, still filed under Spanish.
    assert await _segments(booth) == [(None, "es", "Día 1: buenos días.", 1)]
    assert await _transcript(booth, "es") == ["Día 1: buenos días."]

    await _record(booth, "de", "Tag 2: guten Morgen.")
    assert await _transcript(booth, "de") == ["Tag 2: guten Morgen."]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        deleted = await c.post(
            booth["url"].removesuffix("/edit") + "/delete",
            headers=ORIGIN,
            cookies=booth["cookies"],
            follow_redirects=False,
        )
    assert deleted.status_code == 303
    async with get_session() as s:
        assert await s.get(DBBooth, booth["booth"]) is None
    # Deleting the German booth never removes the Spanish transcript it no longer shows.
    assert [row[1:] for row in await _segments(booth)] == [
        ("es", "Día 1: buenos días.", 1),
        ("de", "Tag 2: guten Morgen.", 1),
    ]


async def test_keeping_the_code_keeps_the_transcript_linked(booth):
    await _record(booth, "es", "Hola.")
    resp = await _edit(booth, {"language_code": "ES", "language_name": "Español"})
    assert resp.status_code == 303
    assert await _segments(booth) == [(booth["booth"], "es", "Hola.", 1)]


async def test_a_refused_code_change_keeps_the_transcript_linked(booth):
    await _record(booth, "es", "Hola.")
    await _join(booth)
    resp = await _edit(booth, {"language_code": "de"})
    assert resp.status_code == 409
    assert await _segments(booth) == [(booth["booth"], "es", "Hola.", 1)]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"language_name": "   ", "language_code": "es"}, "Language name is required."),
        ({"language_name": "Castilian", "language_code": "   "}, "Language code is required."),
        ({"language_name": "x" * 101, "language_code": "es"}, "Language name must be 100 characters or fewer."),
    ],
)
async def test_booth_edit_rejects_blank_or_overlong_fields(booth, data, expected):
    resp = await _edit(booth, data)
    assert resp.status_code == 400
    assert resp.json()["detail"] == expected
    assert await _saved(booth) == ("es", "Spanish")

    html_resp = await _edit(booth, data, accept="text/html")
    assert html_resp.status_code == 400
    assert expected in html_resp.text
    assert 'role="alert"' in html_resp.text
    assert await _saved(booth) == ("es", "Spanish")


@pytest.mark.parametrize(
    ("display_name", "expected"),
    [
        ("   ", "Room name is required."),
        ("x" * 201, "Room name must be 200 characters or fewer."),
    ],
)
async def test_room_edit_rejects_blank_or_overlong_display_name(booth, display_name, expected):
    url = f"/admin/events/{booth['event']}/rooms/{booth['room']}/edit"
    form = {"form_section": "general", "display_name": display_name, "audio_delay_ms": "0"}
    resp = await _edit(booth, form, url=url)
    assert resp.status_code == 400
    assert resp.json()["detail"] == expected

    html_resp = await _edit(booth, form, url=url, accept="text/html")
    assert html_resp.status_code == 400
    assert expected in html_resp.text
    assert "role='alert'" in html_resp.text

    async with get_session() as s:
        assert (await s.get(Room, booth["room"])).display_name == "Hall"


async def test_room_edit_allows_partial_general_update_without_display_name(booth):
    url = f"/admin/events/{booth['event']}/rooms/{booth['room']}/edit"
    resp = await _edit(booth, {"form_section": "general", "audio_delay_ms": "250"}, url=url)
    assert resp.status_code == 303

    async with get_session() as s:
        room = await s.get(Room, booth["room"])
        assert room.display_name == "Hall"
        assert room.audio_delay_ms == 250


async def test_edit_rejects_non_text_multipart_fields(booth):
    room_url = f"/admin/events/{booth['event']}/rooms/{booth['room']}/edit"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        room_resp = await c.post(
            room_url,
            data={"form_section": "general", "audio_delay_ms": "0"},
            files={"display_name": ("name.txt", b"Uploaded", "text/plain")},
            headers=ORIGIN,
            cookies=booth["cookies"],
            follow_redirects=False,
        )
        booth_resp = await c.post(
            booth["url"],
            files={"language_name": ("name.txt", b"Uploaded", "text/plain")},
            headers=ORIGIN,
            cookies=booth["cookies"],
            follow_redirects=False,
        )
    assert room_resp.status_code == 400
    assert room_resp.json()["detail"] == "Room name must be text."
    assert booth_resp.status_code == 400
    assert booth_resp.json()["detail"] == "Language name must be text."
    assert await _saved(booth) == ("es", "Spanish")
    async with get_session() as s:
        assert (await s.get(Room, booth["room"])).display_name == "Hall"
