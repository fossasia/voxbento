"""Signing in lands on the page where people act, not on the account page."""

from __future__ import annotations

import secrets
from datetime import date

import pytest

from portal.database import create_auth_token, get_session
from portal.models import HostingRequest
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
