"""An ID in the URL that no INTEGER column can hold is answered like any other missing ID."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi_app import app
from portal.auth import create_user_token
from portal.database import configure, create_event, create_room, create_user, dispose, get_session, init_db
from portal.models import EventMembership

# The largest ID an INTEGER primary key holds in PostgreSQL.
MAX_ID = 2**31 - 1
# More than SQLite can bind, which is what used to raise in these tests.
TOO_BIG = 2**63


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
async def seeded():
    async with get_session() as session:
        admin = await create_user(session, email="admin@example.com", display_name="Admin", is_admin=True)
        owner = await create_user(session, email="owner@example.com", display_name="Owner")
        event = await create_event(session, slug="conf", display_name="Conf")
        session.add(EventMembership(user_id=owner.id, event_id=event.id, role="event_owner"))
        # An Eventyay room ID is text, so it may be a number no INTEGER column could hold.
        await create_room(session, event_id=event.id, display_name="Hall", eventyay_room_id=str(TOO_BIG))
        await session.commit()
        return {
            "event": event.id,
            "admin": {"user_token": create_user_token(user_id=admin.id, email="admin@example.com")},
            "owner": {"user_token": create_user_token(user_id=owner.id, email="owner@example.com")},
        }


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        "/admin/events/{big}/",
        "/admin/events/{big}/usage/",
        "/admin/events/{big}/attendance/",
        "/admin/events/{event}/rooms/{big}/",
        "/admin/users/{big}/",
    ],
)
async def test_admin_page_with_an_out_of_range_id_is_not_found(seeded, path):
    async with _client() as http:
        response = await http.get(path.format(big=TOO_BIG, event=seeded["event"]), cookies=seeded["admin"])
    assert response.status_code == 404


@pytest.mark.anyio
async def test_workspace_page_with_an_out_of_range_id_is_not_found(seeded):
    async with _client() as http:
        response = await http.get(f"/workspace/events/{seeded['event']}/rooms/{TOO_BIG}/", cookies=seeded["owner"])
    assert response.status_code == 404


@pytest.mark.anyio
async def test_the_largest_id_a_column_can_hold_still_reaches_the_page(seeded):
    async with _client() as http:
        missing = await http.get(f"/admin/events/{MAX_ID}/", cookies=seeded["admin"])
        found = await http.get(f"/admin/events/{seeded['event']}/", cookies=seeded["admin"])
    assert missing.status_code == 404
    assert found.status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize(
    "event_id",
    [
        f"-{TOO_BIG + 1}",
        f"+{TOO_BIG}",
        f"%20{TOO_BIG}",
        f"%C2%A0{TOO_BIG}%C2%A0",
        f"{TOO_BIG:_}",
        f"{TOO_BIG}.0",
        f"000{TOO_BIG}",
        "9" * 5000,
    ],
    ids=[
        "negative",
        "plus-sign",
        "leading-space",
        "no-break-spaces",
        "underscores",
        "decimal-point",
        "leading-zeros",
        "5000-digits",
    ],
)
async def test_every_spelling_of_an_out_of_range_id_is_not_found(seeded, event_id):
    async with _client() as http:
        response = await http.get(f"/admin/events/{event_id}/", cookies=seeded["admin"])
    assert response.status_code == 404


@pytest.mark.anyio
async def test_a_text_id_made_of_many_digits_still_resolves(seeded):
    async with _client() as http:
        response = await http.get(
            f"/admin/events/by-slug/conf/rooms/{TOO_BIG}/?by=eventyay", cookies=seeded["admin"], follow_redirects=False
        )
    assert response.status_code == 303
    assert f"/events/{seeded['event']}/rooms/" in response.headers["location"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("value", "out_of_range"),
    [
        ("2147483647", False),
        ("2147483648", True),
        ("-2147483648", False),
        ("-2147483649", True),
    ],
)
async def test_the_range_is_the_one_a_postgresql_integer_column_holds(value, out_of_range):
    from portal.utils import is_out_of_range_id

    assert is_out_of_range_id(value) is out_of_range


@pytest.mark.anyio
async def test_every_integer_primary_key_is_a_32_bit_integer_column():
    """The range check assumes INTEGER keys; a BIGINT key would need a wider range."""
    from sqlalchemy import BigInteger, Integer

    from portal.models import Base

    for table in Base.metadata.tables.values():
        for column in table.primary_key.columns:
            if isinstance(column.type, Integer):
                assert not isinstance(column.type, BigInteger), f"{table.name}.{column.name}"


@pytest.mark.anyio
@pytest.mark.parametrize("event_id", [2**31, -(2**31) - 1])
async def test_an_id_outside_the_postgresql_integer_range_is_not_found(seeded, event_id):
    async with _client() as http:
        response = await http.get(f"/admin/events/{event_id}/", cookies=seeded["admin"])
    assert response.status_code == 404


@pytest.mark.anyio
async def test_a_number_written_in_other_decimal_digits_is_still_a_validation_error(seeded):
    arabic_indic = str(TOO_BIG).translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))
    async with _client() as http:
        response = await http.get(f"/admin/events/{arabic_indic}/", cookies=seeded["admin"])
    assert response.status_code == 422


@pytest.mark.anyio
@pytest.mark.parametrize("event_id", [f"{TOO_BIG}_", f"9__{TOO_BIG}", f"{TOO_BIG}.5", f"_{TOO_BIG}"])
async def test_a_malformed_number_is_still_a_validation_error(seeded, event_id):
    async with _client() as http:
        response = await http.get(f"/admin/events/{event_id}/", cookies=seeded["admin"])
    assert response.status_code == 422


@pytest.mark.anyio
@pytest.mark.parametrize("event_id", [str(TOO_BIG), "9" * 5000], ids=["too-big", "5000-digits"])
async def test_an_organizer_asking_for_an_out_of_range_admin_event_is_not_found(seeded, event_id):
    async with _client() as http:
        response = await http.get(f"/admin/events/{event_id}/", cookies=seeded["owner"], follow_redirects=False)
    assert response.status_code == 404


@pytest.fixture
async def api_token(seeded):
    import hashlib
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select

    from portal.models import DeveloperAccount, OAuthClient, OAuthToken, User

    async with get_session() as session:
        owner = (await session.execute(select(User).where(User.email == "owner@example.com"))).scalar_one()
        account = DeveloperAccount(user_id=owner.id, status="approved")
        session.add(account)
        await session.flush()
        client = OAuthClient(developer_account_id=account.id, client_id="range-client", name="Range")
        session.add(client)
        await session.flush()
        session.add(
            OAuthToken(
                client_id=client.id,
                user_id=owner.id,
                event_id=seeded["event"],
                scopes=["booths:read"],
                access_token_hash=hashlib.sha256(b"range-token").hexdigest(),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await session.commit()
    return {"Authorization": "Bearer range-token"}


@pytest.mark.anyio
@pytest.mark.parametrize("room_id", [str(TOO_BIG + 1), str(2**31), "9" * 5000], ids=["64-bit", "32-bit", "5000-digits"])
async def test_api_room_route_with_an_out_of_range_numeric_id_is_not_found(api_token, room_id):
    async with _client() as http:
        response = await http.get(f"/api/v1/events/conf/rooms/{room_id}/booths", headers=api_token)
    assert response.status_code == 404
