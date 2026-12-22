"""Signing in lands on the page where people act, not on the account page."""

from __future__ import annotations

import secrets
from datetime import date

import pytest

from portal.auth import decode_token, generate_admin_csrf_token
from portal.database import (
    create_auth_token,
    create_booth,
    create_event,
    create_room,
    get_session,
    get_user_by_email,
    list_booth_memberships_for_user,
    update_user,
)
from portal.models import HostingRequest
from portal.utils import local_path
from tests.test_user_menu import client, make_user, setup_db  # noqa: F401

HOMES = pytest.mark.parametrize(("is_admin", "home"), [(False, "/workspace/"), (True, "/admin/")])


async def _token(user_id: int, token_type: str) -> str:
    value = secrets.token_hex(32)
    async with get_session() as session:
        await create_auth_token(session, jti=value, user_id=user_id, token_type=token_type)
    return value


@pytest.mark.anyio
@HOMES
async def test_every_way_of_signing_in_lands_on_the_persons_home(is_admin, home):
    user_id, cookies = await make_user("priya@example.org", "Priya", is_admin=is_admin)
    verification = await _token(user_id, "verification")
    magic = await _token(user_id, "magic_link")
    reset = await _token(user_id, "password_reset")

    async with client() as http:
        password = await http.post("/login", data={"email": "priya@example.org", "password": "pw123456"})
    async with client() as http:
        verified = await http.get(f"/auth/verify/{verification}")
    async with client() as http:
        linked = await http.get(f"/auth/magic/{magic}")
    async with client() as http:
        already_login = await http.get("/login", cookies=cookies)
        already_register = await http.get("/register", cookies=cookies)
    async with client() as http:
        was_reset = await http.post(f"/auth/reset/{reset}", data={"password": "brandnewpassword123"})

    assert password.headers["location"] == home
    assert verified.headers["location"] == home
    assert linked.headers["location"] == f"{home}?auth_sync=1"
    assert already_login.headers["location"] == home
    assert already_register.headers["location"] == home
    assert was_reset.headers["location"] == home


@pytest.mark.anyio
async def test_a_requested_page_wins_over_the_home():
    user_id, cookies = await make_user("priya@example.org", "Priya")
    magic = await _token(user_id, "magic_link")
    async with client() as http:
        signed_out = await http.get("/account")
        password = await http.post(
            "/login", data={"email": "priya@example.org", "password": "pw123456", "next_url": "/account"}
        )
    async with client() as http:
        linked = await http.get(f"/auth/magic/{magic}?next=/interpreter")
    async with client() as http:
        already = await http.get("/login?next=/interpreter", cookies=cookies)
        unsafe = await http.get("/login?next=//evil.example", cookies=cookies)
    assert signed_out.headers["location"] == "/login?next=/account"
    assert password.headers["location"] == "/account"
    assert linked.headers["location"] == "/interpreter?auth_sync=1"
    assert already.headers["location"] == "/interpreter"
    assert unsafe.headers["location"] == "/workspace/"


@pytest.mark.anyio
async def test_empty_my_events_offers_hosting_access():
    user_id, regular = await make_user("priya@example.org", "Priya")
    _, host = await make_user("host@example.org", "Host", can_host=True)
    async with client() as http:
        before = await http.get("/workspace/", cookies=regular)
        for_host = await http.get("/workspace/", cookies=host)
    async with get_session() as session:
        session.add(
            HostingRequest(
                user_id=user_id,
                organization="FOSSASIA",
                event_name="Summit",
                event_starts_on=date(2027, 3, 1),
                event_ends_on=date(2027, 3, 2),
                languages="English, Vietnamese",
            )
        )
    async with client() as http:
        pending = await http.get("/workspace/", cookies=regular)
    link = 'href="/account/hosting-request"'
    assert link in before.text
    assert link not in for_host.text
    assert link not in pending.text
    assert "waiting for review" in pending.text


def _emailed_path(monkeypatch) -> list[str]:
    """Collect the path of every link queued for email."""
    paths: list[str] = []

    async def queue(session, kind, email, context, **kwargs):
        for value in context.values():
            if isinstance(value, str) and "/auth/" in value:
                paths.append("/auth/" + value.split("/auth/", 1)[1])

    monkeypatch.setattr("portal.routers.auth.queue_notification", queue)
    monkeypatch.setattr("portal.routers.admin.queue_notification", queue)
    return paths


@pytest.mark.anyio
async def test_a_requested_page_survives_registration(monkeypatch):
    paths = _emailed_path(monkeypatch)
    async with client() as http:
        login_page = await http.get("/login?next=/interpreter")
        form = await http.get("/register?next=/interpreter")
        await http.post("/register?next=/interpreter", data={"email": "new@example.org", "display_name": "New"})
        verified = await http.get(paths[0])
    assert 'href="/register?next=/interpreter"' in login_page.text
    assert 'action="/register?next=/interpreter"' in form.text
    assert verified.headers["location"] == "/interpreter"


@pytest.mark.anyio
async def test_a_requested_page_survives_a_password_reset(monkeypatch):
    paths = _emailed_path(monkeypatch)
    await make_user("priya@example.org", "Priya")
    async with client() as http:
        await http.post("/api/auth/forgot-password", json={"email": "priya@example.org", "next_url": "/interpreter"})
        form = await http.get(paths[0])
        short = await http.post(paths[0], data={"password": "short"})
        reset = await http.post(paths[0], data={"password": "brandnewpassword123"})
    action = f'action="{paths[0].replace("%2F", "/")}"'
    assert action in form.text
    assert action in short.text
    assert reset.headers["location"] == "/interpreter"


@pytest.mark.parametrize("url", ["///evil.example/", "////evil.example", "//evil.example", "http://[", "//["])
@pytest.mark.anyio
async def test_only_paths_on_this_site_are_followed(url):
    assert local_path(url) == ""


@pytest.mark.anyio
async def test_an_off_site_page_is_not_emailed(monkeypatch):
    paths = _emailed_path(monkeypatch)
    await make_user("priya@example.org", "Priya")
    async with client() as http:
        await http.post(
            "/api/auth/forgot-password", json={"email": "priya@example.org", "next_url": "https://evil.example/"}
        )
        reset = await http.post(f"{paths[0]}?next=//evil.example", data={"password": "brandnewpassword123"})
    assert "next=" not in paths[0]
    assert reset.headers["location"] == "/workspace/"


@pytest.mark.anyio
@HOMES
async def test_the_home_follows_the_database_not_an_old_token(is_admin, home):
    user_id, cookies = await make_user("priya@example.org", "Priya", is_admin=not is_admin)
    async with get_session() as session:
        await update_user(session, user_id, is_admin=is_admin)
    async with client() as http:
        login = await http.get("/login", cookies=cookies)
        register = await http.get("/register", cookies=cookies)
    assert login.headers["location"] == home
    assert register.headers["location"] == home


@pytest.mark.anyio
async def test_booth_invitations_open_my_events_and_tell_rooms_apart(monkeypatch):
    paths = _emailed_path(monkeypatch)
    _, admin = await make_user("admin@example.org", "Admin", is_admin=True)
    async with get_session() as session:
        event = await create_event(session, slug="summit", display_name="Summit")
        booths = []
        for name in ("Hall A", "Hall B"):
            room = await create_room(session, event_id=event.id, display_name=name)
            booth = await create_booth(
                session, event_id=event.id, room_id=room.id, language_code="zh", language_name="Chinese"
            )
            booths.append(f"/admin/events/{event.id}/rooms/{room.id}/booths/{booth.id}/members/")
    csrf = generate_admin_csrf_token(decode_token(admin["user_token"])["jti"])
    form = {"email": "mei@example.org", "role": "interpreter", "csrf_token": csrf}
    cookies = {**admin, "admin_csrf": csrf}

    async with client() as http:
        for members in booths:
            added = await http.post(members, data=form, cookies=cookies)
            assert added.status_code == 303, added.text
    async with get_session() as session:
        mei = await get_user_by_email(session, "mei@example.org")
        membership = (await list_booth_memberships_for_user(session, mei.id))[0]
    async with client() as http:
        first = next(m for m in booths if f"/booths/{membership.booth_id}/" in m)
        await http.post(f"{first}{membership.id}/invite", data={"csrf_token": csrf}, cookies=cookies)

    assert len(paths) == 3
    for path in paths:
        async with client() as http:
            opened = await http.get(path)
        assert opened.headers["location"] == "/workspace/?auth_sync=1"
    async with client() as http:
        page = await http.get(opened.headers["location"], cookies={"user_token": opened.cookies["user_token"]})
    assert "Enter booth · Hall A · Chinese" in page.text
    assert "Enter booth · Hall B · Chinese" in page.text
