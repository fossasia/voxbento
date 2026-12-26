"""Async database engine, session factory, and CRUD helpers.

Usage::

    from portal.database import get_session, create_event, get_event_by_slug

    async with get_session() as session:
        event = await create_event(session, slug='pycon2026', display_name='PyCon 2026')

For testing, call ``init_db()`` to create all tables without Alembic.
To override the database URL in tests, call ``configure(url)`` before
any database operations.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone

import sqlalchemy as sa
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import joinedload, load_only, selectinload

from portal.config import settings
from portal.models import (
    HOSTING_REQUEST_OPEN,
    AuthToken,
    Base,
    BoothMembership,
    DBBooth,
    DeveloperAccount,
    Event,
    EventAPIKey,
    EventMembership,
    HostingRequest,
    InviteToken,
    MeetingReport,
    Room,
    RoomMembership,
    TranscriptSegment,
    UsageMetric,
    User,
    generate_public_id,
    generate_token,
    utc_now,
)
from portal.roles import EVENT_OWNER
from portal.webhooks.room_changes import ChangeTrackingSession

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Engine lifecycle — lazy init, overridable for tests
# ---------------------------------------------------------------------------

_engine = None
_async_session_factory = None


def _make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, sync_session_class=ChangeTrackingSession)


def _get_engine():
    global _engine, _async_session_factory
    if _engine is None:
        from portal.config import settings

        _engine = create_async_engine(settings.database_url, echo=settings.debug)

        if settings.database_url.startswith("sqlite"):
            from sqlalchemy import event

            @event.listens_for(_engine.sync_engine, "connect")
            def set_sqlite_pragma(dbapi_connection, connection_record):
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.close()

        _async_session_factory = _make_session_factory(_engine)
    return _engine


def _get_session_factory():
    if _async_session_factory is None:
        _get_engine()
    return _async_session_factory


def configure(url: str, *, echo: bool = False) -> None:
    """Override the database URL. Useful for tests or manual setup.

    Must be called before any database operations.  Calling it again
    replaces the engine (the old engine is NOT disposed — call
    ``dispose()`` first if you need that).
    """
    global _engine, _async_session_factory
    _engine = create_async_engine(url, echo=echo)

    if url.startswith("sqlite"):
        from sqlalchemy import event

        @event.listens_for(_engine.sync_engine, "connect")
        def set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    _async_session_factory = _make_session_factory(_engine)


async def dispose() -> None:
    """Dispose the current engine (close connection pool)."""
    global _engine, _async_session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _async_session_factory = None


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------


@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession]:
    factory = _get_session_factory()
    async with factory() as session:
        async with session.begin():
            yield session


async def get_db_session() -> AsyncGenerator[AsyncSession]:
    """FastAPI dependency for database sessions."""
    async with get_session() as session:
        yield session


async def init_db() -> None:
    """Create all tables (for testing / development without Alembic)."""
    engine = _get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def drop_db() -> None:
    """Drop all tables (for testing teardown)."""
    engine = _get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# ---------------------------------------------------------------------------
# Event CRUD
# ---------------------------------------------------------------------------


async def create_event(
    session: AsyncSession,
    *,
    slug: str,
    display_name: str,
    owner_user_id: int | None = None,
) -> Event:
    ev = Event(slug=slug, display_name=display_name)
    session.add(ev)
    await session.flush()
    if owner_user_id is not None:
        membership = EventMembership(
            event_id=ev.id,
            user_id=owner_user_id,
            role=EVENT_OWNER,
        )
        session.add(membership)
        await session.flush()
    return ev


create_event_with_owner = create_event


async def get_event_by_slug(session: AsyncSession, slug: str) -> Event | None:
    result = await session.execute(select(Event).where(Event.slug == slug, Event.deleted_at.is_(None)))
    return result.scalar_one_or_none()


async def get_event_by_id(session: AsyncSession, event_id: int) -> Event | None:
    result = await session.execute(select(Event).where(Event.id == event_id, Event.deleted_at.is_(None)))
    return result.scalar_one_or_none()


def escape_event_search_term(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def count_events(
    session: AsyncSession,
    *,
    allowed_event_ids: set[int] | None = None,
    search: str | None = None,
) -> int:
    stmt = select(func.count(Event.id)).where(Event.deleted_at.is_(None))
    if allowed_event_ids is not None:
        stmt = stmt.where(Event.id.in_(allowed_event_ids))
    if search:
        search_pattern = f"%{escape_event_search_term(search)}%"
        stmt = stmt.where(
            or_(
                Event.slug.ilike(search_pattern, escape="\\"),
                Event.display_name.ilike(search_pattern, escape="\\"),
            )
        )
    result = await session.execute(stmt)
    return result.scalar_one()


async def list_events(
    session: AsyncSession,
    *,
    limit: int = 100,
    offset: int = 0,
    allowed_event_ids: set[int] | None = None,
    search: str | None = None,
) -> list[Event]:
    stmt = select(Event).where(Event.deleted_at.is_(None)).order_by(Event.created_at)
    if allowed_event_ids is not None:
        stmt = stmt.where(Event.id.in_(allowed_event_ids))
    if search:
        search_pattern = f"%{escape_event_search_term(search)}%"
        stmt = stmt.where(
            or_(
                Event.slug.ilike(search_pattern, escape="\\"),
                Event.display_name.ilike(search_pattern, escape="\\"),
            )
        )
    result = await session.execute(stmt.limit(limit).offset(offset))
    return list(result.scalars().all())


async def delete_event(session: AsyncSession, event_id: int) -> bool:
    ev = await get_event_by_id(session, event_id)
    if ev is None:
        return False
    # Break the rooms.relay_booth_id -> booths.id <-> booths.room_id -> rooms.id cycle.
    # Scope by booth, not by the room's event: admin_edit_room assigns relay_booth_id
    # straight from the form, so a room in another event can point at one of these booths.
    # Assign the relationship, not the column. The unit of work builds its delete graph
    # from mapper state, so a Room still in the identity map keeps the stale edge and
    # raises CircularDependencyError no matter what the row now says.
    booth_ids = select(DBBooth.id).where(DBBooth.event_id == event_id)
    relaying = await session.execute(select(Room).where(Room.relay_booth_id.in_(booth_ids)))
    for room in relaying.scalars().all():
        room.relay_booth = None
    await session.flush()
    # Removing a booth keeps its transcript (booth_id is SET NULL), but deleting the event
    # still deletes everything its booths recorded, even in a room of another event.
    await session.execute(sa.delete(TranscriptSegment).where(TranscriptSegment.booth_id.in_(booth_ids)))

    await session.delete(ev)
    await session.flush()
    return True


# ---------------------------------------------------------------------------
# Room CRUD
# ---------------------------------------------------------------------------


async def create_room(
    session: AsyncSession,
    *,
    event_id: int,
    display_name: str,
    eventyay_room_id: str | None = None,
    jitsi_url: str | None = None,
) -> Room:
    room = Room(event_id=event_id, display_name=display_name, eventyay_room_id=eventyay_room_id, jitsi_url=jitsi_url)
    session.add(room)
    await session.flush()
    return room


async def get_room_by_id(session: AsyncSession, room_id: int) -> Room | None:
    from sqlalchemy.orm import selectinload

    result = await session.execute(
        select(Room).options(selectinload(Room.translation_languages)).where(Room.id == room_id)
    )
    return result.scalar_one_or_none()


def _room_search_clause(search: str | None):
    if not search or not search.strip():
        return None
    escaped_search = search.strip().replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
    return Room.display_name.ilike(f"%{escaped_search}%", escape="\\")


async def count_rooms_for_event(session: AsyncSession, event_id: int, *, search: str | None = None) -> int:
    stmt = select(func.count(Room.id)).where(Room.event_id == event_id)
    search_clause = _room_search_clause(search)
    if search_clause is not None:
        stmt = stmt.where(search_clause)
    result = await session.execute(stmt)
    return result.scalar_one()


async def list_rooms_for_event(
    session: AsyncSession,
    event_id: int,
    *,
    search: str | None = None,
    limit: int | None = 100,
    offset: int = 0,
) -> list[Room]:
    from sqlalchemy.orm import selectinload

    query = select(Room).options(selectinload(Room.translation_languages)).where(Room.event_id == event_id)
    search_clause = _room_search_clause(search)
    if search_clause is not None:
        query = query.where(search_clause)
    query = query.order_by(Room.created_at, Room.id)
    if limit is not None:
        query = query.limit(limit)
    if offset:
        query = query.offset(offset)

    result = await session.execute(query)
    return list(result.scalars().all())


async def delete_room(session: AsyncSession, room_id: int) -> bool:
    room = await get_room_by_id(session, room_id)
    if room is None:
        return False
    # Break the circular FK cycle: rooms.relay_booth_id → booths.id ↔ booths.room_id → rooms.id
    # Assign the relationship, not the column, so a Room already in the identity map
    # drops the edge too. Other rooms can relay from this room's booths, so clear those
    # as well or they point at booths that are about to go.
    room.relay_booth = None
    await session.flush()
    # delete all booths belonging to this room explicitly
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select as sa_select

    # First delete booth memberships and tokens
    booth_ids = sa_select(DBBooth.id).where(DBBooth.room_id == room_id)
    relaying = await session.execute(select(Room).where(Room.relay_booth_id.in_(booth_ids)))
    for other in relaying.scalars().all():
        other.relay_booth = None
    await session.flush()
    await session.execute(sa_delete(BoothMembership).where(BoothMembership.booth_id.in_(booth_ids)))
    await session.execute(sa_delete(InviteToken).where(InviteToken.booth_id.in_(booth_ids)))
    await session.execute(sa_delete(DBBooth).where(DBBooth.room_id == room_id))
    await session.flush()
    # now safe to delete the room
    await session.delete(room)
    await session.flush()
    return True


# ---------------------------------------------------------------------------
# DBBooth CRUD
# ---------------------------------------------------------------------------


async def create_booth(
    session: AsyncSession,
    *,
    event_id: int,
    room_id: int,
    language_code: str,
    language_name: str,
) -> DBBooth:
    booth = DBBooth(
        event_id=event_id,
        room_id=room_id,
        language_code=language_code,
        language_name=language_name,
    )
    session.add(booth)
    await session.flush()
    return booth


async def get_booth_by_id(session: AsyncSession, booth_id: int) -> DBBooth | None:
    from sqlalchemy.orm import selectinload

    result = await session.execute(
        select(DBBooth)
        .options(joinedload(DBBooth.event), selectinload(DBBooth.translation_languages))
        .where(DBBooth.id == booth_id),
    )
    return result.scalar_one_or_none()


async def count_booths_for_event(session: AsyncSession, event_id: int) -> int:
    result = await session.execute(select(func.count(DBBooth.id)).where(DBBooth.event_id == event_id))
    return result.scalar_one()


async def list_booths_for_event(
    session: AsyncSession,
    event_id: int,
    *,
    limit: int | None = 100,
    offset: int = 0,
) -> list[DBBooth]:
    from sqlalchemy.orm import selectinload

    query = (
        select(DBBooth)
        .join(Room, Room.id == DBBooth.room_id)
        .options(
            joinedload(DBBooth.event),
            joinedload(DBBooth.room),
            selectinload(DBBooth.translation_languages),
        )
        # A booth must belong to the room's event; keep inconsistent rows out of every list.
        .where(DBBooth.event_id == event_id, DBBooth.event_id == Room.event_id)
        .order_by(DBBooth.language_code)
    )
    if limit is not None:
        query = query.limit(limit)
    if offset:
        query = query.offset(offset)

    result = await session.execute(query)
    return list(result.scalars().all())


async def list_all_booths_for_events(
    session: AsyncSession,
    event_ids: list[int],
) -> dict[int, list[DBBooth]]:
    """Return a mapping of event_id → list[DBBooth] for the given event IDs.

    Executes a single query instead of one-per-event. Returns an empty list
    for any event_id that has no booths.
    """
    if not event_ids:
        return {}
    from sqlalchemy.orm import selectinload

    result = await session.execute(
        select(DBBooth)
        .join(Room, Room.id == DBBooth.room_id)
        .options(
            joinedload(DBBooth.event),
            joinedload(DBBooth.room),
            selectinload(DBBooth.translation_languages),
        )
        # A booth must belong to the room's event; keep inconsistent rows out of every list.
        .where(DBBooth.event_id.in_(event_ids), DBBooth.event_id == Room.event_id)
        .order_by(DBBooth.event_id, DBBooth.room_id, DBBooth.language_code),
    )
    booths_by_event: dict[int, list[DBBooth]] = {eid: [] for eid in event_ids}
    for booth in result.scalars().all():
        booths_by_event[booth.event_id].append(booth)
    return booths_by_event


async def list_booths_for_room(session: AsyncSession, room_id: int) -> list[DBBooth]:
    from sqlalchemy.orm import selectinload

    result = await session.execute(
        select(DBBooth)
        .join(Room, Room.id == DBBooth.room_id)
        .options(joinedload(DBBooth.event), selectinload(DBBooth.translation_languages))
        # A booth must belong to the room's event; keep inconsistent rows out of every list.
        .where(DBBooth.room_id == room_id, DBBooth.event_id == Room.event_id)
        .order_by(DBBooth.language_code),
    )
    return list(result.scalars().all())


async def delete_booth(session: AsyncSession, booth_id: int) -> bool:
    booth = await get_booth_by_id(session, booth_id)
    if booth is None:
        return False
    # rooms.relay_booth_id declares ondelete="SET NULL" and SQLite runs with FKs ON, so
    # the database clears the row itself. Clear it here too, and assign the relationship
    # rather than the column: a Room already loaded in this session otherwise keeps
    # resolving relay_booth to the booth just deleted, and a read later in the same
    # request would build a relay URL from it.
    result = await session.execute(select(Room).where(Room.relay_booth_id == booth_id))
    for room in result.scalars().all():
        room.relay_booth = None
    await session.flush()
    await session.delete(booth)
    await session.flush()
    return True


# ---------------------------------------------------------------------------
# InviteToken CRUD
# ---------------------------------------------------------------------------


async def create_invite_token(
    session: AsyncSession,
    *,
    booth_id: int,
    role: str,
    label: str = "",
    expires_at: datetime | None = None,
    created_by: str = "",
    public_id: str | None = None,
) -> InviteToken:
    token = InviteToken(
        token=generate_token(),
        public_id=public_id or generate_public_id(),
        booth_id=booth_id,
        role=role,
        label=label,
        expires_at=expires_at,
        created_by=created_by,
    )
    session.add(token)
    await session.flush()
    return token


async def get_invite_token(session: AsyncSession, token_str: str) -> InviteToken | None:
    result = await session.execute(
        select(InviteToken)
        .options(joinedload(InviteToken.booth).joinedload(DBBooth.event))
        .where(InviteToken.token == token_str),
    )
    return result.scalar_one_or_none()


async def get_invite_token_by_public_id(session: AsyncSession, public_id: str) -> InviteToken | None:
    result = await session.execute(
        select(InviteToken)
        .options(joinedload(InviteToken.booth).joinedload(DBBooth.event))
        .where(InviteToken.public_id == public_id),
    )
    return result.scalar_one_or_none()


async def redeem_invite_token(session: AsyncSession, token_str: str) -> InviteToken | None:
    """Mark an invite token as used. Returns the token or None if not found.

    Raises ``ValueError`` if the token is already used or expired.
    """
    tok = await get_invite_token(session, token_str)
    if tok is None:
        return None
    if tok.is_used:
        raise ValueError("Token has already been used.")
    if tok.is_expired:
        raise ValueError("Token has expired.")
    tok.used_at = utc_now()
    await session.flush()
    return tok


async def list_tokens_for_booth(session: AsyncSession, booth_id: int) -> list[InviteToken]:
    result = await session.execute(
        select(InviteToken).where(InviteToken.booth_id == booth_id).order_by(InviteToken.created_at),
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# User CRUD
# ---------------------------------------------------------------------------


async def create_user(
    session: AsyncSession,
    *,
    email: str,
    display_name: str,
    password_hash: str | None = None,
    email_verified: bool = False,
    is_admin: bool = False,
    is_active: bool = True,
    can_host: bool = False,
    hosting_requested_at: datetime | None = None,
    hosting_revoked_at: datetime | None = None,
) -> User:
    user = User(
        email=email.strip().lower(),
        display_name=display_name.strip(),
        password_hash=password_hash,
        email_verified=email_verified,
        is_admin=is_admin,
        is_active=is_active,
        can_host=can_host,
        hosting_requested_at=hosting_requested_at,
        hosting_revoked_at=hosting_revoked_at,
    )
    session.add(user)
    await session.flush()
    return user


async def update_user(
    session: AsyncSession,
    user_id: int,
    *,
    password_hash: str | None = None,
    email_verified: bool | None = None,
    is_admin: bool | None = None,
    is_active: bool | None = None,
    last_sign_in_at: datetime | None = None,
) -> User | None:
    user = await get_user_by_id(session, user_id)
    if user:
        if password_hash is not None:
            user.password_hash = password_hash
        if email_verified is not None:
            user.email_verified = email_verified
        if is_admin is not None:
            user.is_admin = is_admin
        if is_active is not None:
            user.is_active = is_active
        if last_sign_in_at is not None:
            await session.execute(
                sa.update(User)
                .where(User.id == user_id)
                .where(or_(User.last_sign_in_at.is_(None), User.last_sign_in_at < last_sign_in_at))
                .values(last_sign_in_at=last_sign_in_at)
                .execution_options(synchronize_session=False)
            )
            await session.flush()
            await session.refresh(user)
        else:
            await session.flush()
    return user


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    result = await session.execute(
        select(User).where(User.email == email.strip().lower()),
    )
    return result.scalar_one_or_none()


async def get_user_by_id(session: AsyncSession, user_id: int) -> User | None:
    result = await session.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def get_session_users(session: AsyncSession, user_ids: set[int]) -> dict[int, User]:
    """Fetch current account status and credential cutoffs for one broadcast."""
    if not user_ids:
        return {}
    result = await session.execute(
        select(User).options(load_only(User.id, User.is_active, User.sessions_valid_after)).where(User.id.in_(user_ids))
    )
    return {user.id: user for user in result.scalars()}


# "Show" filter on the Admin Users page (#765).
USER_FILTERS = {
    "all": None,
    "admins": User.is_admin.is_(True),
    "hosting": User.can_host.is_(True),
    "deactivated": User.is_active.is_(False),
    "unverified": User.email_verified.is_(False),
}


def _user_list_conditions(search: str | None, show: str | None) -> list:
    conditions = []
    if search:
        search_pattern = f"%{escape_event_search_term(search)}%"
        conditions.append(
            or_(
                User.email.ilike(search_pattern, escape="\\"),
                User.display_name.ilike(search_pattern, escape="\\"),
            )
        )
    show_condition = USER_FILTERS.get(show or "all")
    if show_condition is not None:
        conditions.append(show_condition)
    return conditions


async def count_users(session: AsyncSession, search: str | None = None, show: str | None = None) -> int:
    stmt = select(func.count(User.id)).where(*_user_list_conditions(search, show))
    result = await session.execute(stmt)
    return result.scalar_one()


async def count_active_admins(session: AsyncSession) -> int:
    stmt = select(func.count(User.id)).where(User.is_admin.is_(True), User.is_active.is_(True))
    return (await session.execute(stmt)).scalar_one()


USER_SORT_COLUMNS = {
    "id": User.id,
    "email": User.email,
    "display_name": User.display_name,
    "is_admin": User.is_admin,
    "email_verified": User.email_verified,
    "is_active": User.is_active,
    "created_at": User.created_at,
    "last_sign_in_at": User.last_sign_in_at,
}


async def list_users(
    session: AsyncSession,
    *,
    limit: int = 100,
    offset: int = 0,
    search: str | None = None,
    sort_by: str = "created_at",
    sort_order: str = "asc",
    show: str | None = None,
) -> list[User]:
    stmt = select(User).where(*_user_list_conditions(search, show))

    sort_column = USER_SORT_COLUMNS.get(sort_by, User.created_at)
    # Tie-break on id so rows sharing a sort value keep a stable order across pages.
    if sort_order == "desc":
        order_by = (sort_column.desc(), User.id.desc())
    else:
        order_by = (sort_column.asc(), User.id.asc())

    stmt = stmt.order_by(*order_by).limit(limit).offset(offset)

    result = await session.execute(stmt)
    return list(result.scalars().all())


async def update_user_active(session: AsyncSession, user_id: int, *, is_active: bool) -> User | None:
    user = await get_user_by_id(session, user_id)
    if user is None:
        return None
    user.is_active = is_active
    await session.flush()
    return user


async def delete_user(session: AsyncSession, user_id: int) -> bool:
    user = await get_user_by_id(session, user_id)
    if user is None:
        return False
    await session.delete(user)
    await session.flush()
    return True


async def get_developer_account(session: AsyncSession, user_id: int) -> DeveloperAccount | None:
    stmt = select(DeveloperAccount).where(DeveloperAccount.user_id == user_id).order_by(DeveloperAccount.id.desc())
    return (await session.execute(stmt.limit(1))).scalars().first()


async def has_approved_developer_app(session: AsyncSession, user_id: int) -> bool:
    stmt = select(DeveloperAccount.id).where(
        DeveloperAccount.user_id == user_id,
        DeveloperAccount.status == "approved",
    )
    return (await session.execute(stmt.limit(1))).first() is not None


# ---------------------------------------------------------------------------
# HostingRequest CRUD
# ---------------------------------------------------------------------------


async def create_hosting_request(
    session: AsyncSession,
    *,
    user_id: int,
    organization: str,
    event_name: str,
    languages: str,
    event_starts_on: date | None = None,
    event_ends_on: date | None = None,
    message: str = "",
) -> HostingRequest:
    hosting_request = HostingRequest(
        user_id=user_id,
        organization=organization,
        event_name=event_name,
        languages=languages,
        event_starts_on=event_starts_on,
        event_ends_on=event_ends_on,
        message=message,
    )
    session.add(hosting_request)
    await session.flush()
    return hosting_request


async def get_hosting_request(session: AsyncSession, request_id: int) -> HostingRequest | None:
    stmt = select(HostingRequest).options(joinedload(HostingRequest.user)).where(HostingRequest.id == request_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_open_hosting_request(session: AsyncSession, user_id: int) -> HostingRequest | None:
    stmt = (
        select(HostingRequest)
        .options(joinedload(HostingRequest.user))
        .where(
            HostingRequest.user_id == user_id,
            HostingRequest.status == HOSTING_REQUEST_OPEN,
        )
    )
    return (await session.execute(stmt)).scalars().first()


async def list_open_hosting_requests(session: AsyncSession) -> list[HostingRequest]:
    """Open hosting requests, newest first, with the requesting user loaded."""
    stmt = (
        select(HostingRequest)
        .options(joinedload(HostingRequest.user))
        .where(HostingRequest.status == HOSTING_REQUEST_OPEN)
        .order_by(HostingRequest.created_at.desc(), HostingRequest.id.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def count_open_hosting_requests(session: AsyncSession) -> int:
    stmt = select(func.count(HostingRequest.id)).where(HostingRequest.status == HOSTING_REQUEST_OPEN)
    return (await session.execute(stmt)).scalar_one()


async def count_pending_developer_accounts(session: AsyncSession) -> int:
    """Developer API applications waiting for an Admin to approve or reject them."""
    stmt = select(func.count(DeveloperAccount.id)).where(DeveloperAccount.status == "pending")
    return (await session.execute(stmt)).scalar_one()


async def close_hosting_request(
    session: AsyncSession,
    hosting_request: HostingRequest,
    *,
    status: str,
    decided_by_user_id: int | None,
    decline_reason: str | None = None,
) -> None:
    """Record the outcome of an open request and clear the user's pending flag."""
    hosting_request.status = status
    hosting_request.decided_by_user_id = decided_by_user_id
    hosting_request.decided_at = utc_now()
    hosting_request.decline_reason = decline_reason
    if hosting_request.user is not None:
        hosting_request.user.hosting_requested_at = None
    await session.flush()


async def close_open_hosting_request(
    session: AsyncSession,
    user_id: int,
    *,
    status: str,
    decided_by_user_id: int | None,
) -> None:
    """Close the user's open request, if any, when access is decided elsewhere."""
    hosting_request = await get_open_hosting_request(session, user_id)
    if hosting_request is not None:
        await close_hosting_request(session, hosting_request, status=status, decided_by_user_id=decided_by_user_id)


# ---------------------------------------------------------------------------
# EventMembership CRUD
# ---------------------------------------------------------------------------


async def set_event_membership(
    session: AsyncSession,
    *,
    user_id: int,
    event_id: int,
    role: str,
) -> EventMembership:
    """Create or update a user's role for an event."""
    result = await session.execute(
        select(EventMembership).where(
            EventMembership.user_id == user_id,
            EventMembership.event_id == event_id,
        ),
    )
    membership = result.scalar_one_or_none()
    if membership:
        membership.role = role
    else:
        membership = EventMembership(user_id=user_id, event_id=event_id, role=role)
        session.add(membership)
    await session.flush()
    return membership


async def remove_event_membership(session: AsyncSession, membership_id: int) -> bool:
    result = await session.execute(
        select(EventMembership).where(EventMembership.id == membership_id),
    )
    membership = result.scalar_one_or_none()
    if membership is None:
        return False
    await session.delete(membership)
    await session.flush()
    return True


async def list_memberships_for_event(session: AsyncSession, event_id: int) -> list[EventMembership]:
    result = await session.execute(
        select(EventMembership)
        .options(joinedload(EventMembership.user))
        .where(EventMembership.event_id == event_id)
        .order_by(EventMembership.created_at),
    )
    return list(result.scalars().all())


async def list_memberships_for_user(session: AsyncSession, user_id: int) -> list[EventMembership]:
    result = await session.execute(
        select(EventMembership)
        .options(joinedload(EventMembership.event))
        .where(EventMembership.user_id == user_id)
        .order_by(EventMembership.created_at),
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# RoomMembership CRUD
# ---------------------------------------------------------------------------


async def set_room_membership(
    session: AsyncSession,
    *,
    user_id: int,
    room_id: int,
    role: str,
) -> RoomMembership:
    """Create or update a user's role for a room."""
    result = await session.execute(
        select(RoomMembership).where(
            RoomMembership.user_id == user_id,
            RoomMembership.room_id == room_id,
        ),
    )
    membership = result.scalar_one_or_none()
    if membership:
        membership.role = role
    else:
        membership = RoomMembership(user_id=user_id, room_id=room_id, role=role)
        session.add(membership)
    await session.flush()
    return membership


async def remove_room_membership(session: AsyncSession, membership_id: int) -> bool:
    result = await session.execute(
        select(RoomMembership).where(RoomMembership.id == membership_id),
    )
    membership = result.scalar_one_or_none()
    if membership is None:
        return False
    await session.delete(membership)
    await session.flush()
    return True


async def list_memberships_for_room(session: AsyncSession, room_id: int) -> list[RoomMembership]:
    result = await session.execute(
        select(RoomMembership)
        .options(joinedload(RoomMembership.user))
        .where(RoomMembership.room_id == room_id)
        .order_by(RoomMembership.created_at),
    )
    return list(result.scalars().all())


async def list_room_memberships_for_user(session: AsyncSession, user_id: int) -> list[RoomMembership]:
    result = await session.execute(
        select(RoomMembership)
        .options(joinedload(RoomMembership.room).joinedload(Room.event))
        .where(RoomMembership.user_id == user_id)
        .order_by(RoomMembership.created_at),
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# BoothMembership CRUD
# ---------------------------------------------------------------------------


async def set_booth_membership(
    session: AsyncSession,
    *,
    user_id: int,
    booth_id: int,
    role: str,
) -> BoothMembership:
    """Create or update a user's role for a specific booth."""
    result = await session.execute(
        select(BoothMembership).where(
            BoothMembership.user_id == user_id,
            BoothMembership.booth_id == booth_id,
        ),
    )
    membership = result.scalar_one_or_none()
    if membership:
        membership.role = role
    else:
        membership = BoothMembership(user_id=user_id, booth_id=booth_id, role=role)
        session.add(membership)
    await session.flush()
    return membership


async def remove_booth_membership(session: AsyncSession, membership_id: int) -> bool:
    result = await session.execute(
        select(BoothMembership).where(BoothMembership.id == membership_id),
    )
    membership = result.scalar_one_or_none()
    if membership is None:
        return False
    await session.delete(membership)
    await session.flush()
    return True


async def list_memberships_for_booth(session: AsyncSession, booth_id: int) -> list[BoothMembership]:
    result = await session.execute(
        select(BoothMembership)
        .options(joinedload(BoothMembership.user))
        .where(BoothMembership.booth_id == booth_id)
        .order_by(BoothMembership.created_at),
    )
    return list(result.scalars().all())


async def list_booth_memberships_for_user(session: AsyncSession, user_id: int) -> list[BoothMembership]:
    result = await session.execute(
        select(BoothMembership)
        .options(
            joinedload(BoothMembership.booth).joinedload(DBBooth.event),
            joinedload(BoothMembership.booth).joinedload(DBBooth.room),
        )
        .where(BoothMembership.user_id == user_id)
        .order_by(BoothMembership.created_at),
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# Token revocation
# ---------------------------------------------------------------------------


async def revoke_invite_token(session: AsyncSession, token_str: str) -> InviteToken | None:
    """Mark an invite token as used without redeeming it for a membership."""
    tok = await get_invite_token(session, token_str)
    if tok and not tok.is_used:
        tok.used_at = datetime.now(tz=timezone.utc)
        await session.flush()
    return tok


# ---------------------------------------------------------------------------
# Auth Tokens
# ---------------------------------------------------------------------------


async def lock_auth_user(session: AsyncSession, user_id: int) -> User | None:
    """Serialize credential and sign-in token operations until transaction commit.

    A no-op UPDATE locks the row on PostgreSQL and acquires SQLite's writer
    lock, where SELECT FOR UPDATE is ignored. Refresh after waiting for the lock.
    """
    await session.execute(sa.update(User).where(User.id == user_id).values(id=User.id))
    return await session.scalar(sa.select(User).where(User.id == user_id).execution_options(populate_existing=True))


async def create_auth_token(
    session: AsyncSession,
    *,
    user_id: int,
    token_type: str,
    jti: str | None = None,
    expires_in_seconds: int = 900,
) -> AuthToken:
    issued_at = utc_now()
    user = None
    if token_type in {"magic_link", "password_reset"}:
        user = await lock_auth_user(session, user_id)
    if jti is None:
        jti = generate_token()
    expires_at = datetime.now(tz=timezone.utc) + timedelta(seconds=expires_in_seconds)
    tok = AuthToken(
        jti=jti,
        user_id=user_id,
        token_type=token_type,
        expires_at=expires_at,
        created_at=issued_at,
    )
    if user is not None and user.sessions_valid_after is not None:
        cutoff = user.sessions_valid_after.replace(tzinfo=timezone.utc)
        if issued_at <= cutoff:
            # Issuance started before a password operation but waited behind it.
            tok.used_at = cutoff
    session.add(tok)
    await session.flush()
    return tok


async def revoke_auth_token(session: AsyncSession, *, jti: str) -> None:
    """Invalidate one unused auth token by its identifier."""
    await session.execute(
        sa.update(AuthToken)
        .where(AuthToken.jti == jti, AuthToken.used_at.is_(None))
        .values(used_at=datetime.now(tz=timezone.utc))
    )
    await session.flush()


async def revoke_auth_tokens(
    session: AsyncSession,
    *,
    user_id: int,
    token_type: str,
    exclude_jti: str | None = None,
) -> None:
    """Invalidate unused auth tokens, optionally preserving one token."""
    conditions = [
        AuthToken.user_id == user_id,
        AuthToken.token_type == token_type,
        AuthToken.used_at.is_(None),
    ]
    if exclude_jti is not None:
        conditions.append(AuthToken.jti != exclude_jti)
    await session.execute(sa.update(AuthToken).where(*conditions).values(used_at=datetime.now(tz=timezone.utc)))
    await session.flush()


async def get_auth_token(session: AsyncSession, jti: str) -> AuthToken | None:
    stmt = sa.select(AuthToken).options(sa.orm.joinedload(AuthToken.user)).where(AuthToken.jti == jti)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def redeem_auth_token(session: AsyncSession, jti: str, expected_type: str) -> AuthToken | None:
    """Validate, mark as used, and return the token if valid."""
    tok = await get_auth_token(session, jti)
    if tok is None:
        raise ValueError("Invalid token.")
    if expected_type in {"magic_link", "password_reset"}:
        user = await lock_auth_user(session, tok.user_id)
        tok = await session.scalar(
            sa.select(AuthToken).where(AuthToken.jti == jti).execution_options(populate_existing=True)
        )
        if tok is None:
            raise ValueError("Invalid token.")
        if user is None or (
            user.sessions_valid_after is not None
            and tok.created_at.replace(tzinfo=timezone.utc) <= user.sessions_valid_after.replace(tzinfo=timezone.utc)
        ):
            raise ValueError("Token predates the latest password change.")
    if tok.is_expired:
        raise ValueError("Token has expired.")
    if tok.is_used:
        raise ValueError("Token has already been used.")
    if tok.token_type != expected_type:
        raise ValueError("Invalid token type.")

    now = datetime.now(tz=timezone.utc)
    result = await session.execute(
        sa.update(AuthToken)
        .where(
            AuthToken.jti == jti,
            AuthToken.token_type == expected_type,
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > now,
        )
        .values(used_at=now)
        .execution_options(synchronize_session="fetch")
    )
    if result.rowcount != 1:
        raise ValueError("Token has already been used or has expired.")
    return tok


# ---------------------------------------------------------------------------
# Transcripts
# ---------------------------------------------------------------------------

_TRANSCRIPT_LANGUAGE_CODE_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")


async def save_transcript_segment(booth_id_str: str, text: str, room_id: int | None = None) -> int | None:
    """Save a finalized transcript segment to the database asynchronously and return its ID."""
    from sqlalchemy import select

    from portal.models import DBBooth, Event, Room

    if not isinstance(booth_id_str, str) or not booth_id_str.strip():
        return None

    booth_id_str = booth_id_str.strip().lower()

    try:
        async with get_session() as session:
            parsed_room_id: int | None = None
            event_slug: str | None = None
            language_code: str | None = None

            # 1. Check if this is a legacy floor identifier ({event_slug}-floor) matching an explicit room_id
            if booth_id_str.endswith("-floor") and room_id is not None:
                candidate_slug = booth_id_str[: -len("-floor")]
                stmt_legacy = (
                    select(Event.slug)
                    .join(Room, Room.event_id == Event.id)
                    .where(Room.id == room_id, Event.slug == candidate_slug)
                )
                matching_event_slug = await session.scalar(stmt_legacy)
                if matching_event_slug is not None:
                    parsed_room_id = room_id
                    event_slug = matching_event_slug
                    language_code = "floor"

            # 2. Canonical format: {event_slug}-{room_id}-{language_code}
            if parsed_room_id is None:
                parts = booth_id_str.split("-")
                for i in range(len(parts) - 2, 0, -1):
                    cand_room_str = parts[i]
                    if not (cand_room_str.isascii() and cand_room_str.isdigit()):
                        continue

                    try:
                        candidate_room_id = int(cand_room_str)
                    except (ValueError, TypeError):
                        continue

                    cand_event_slug = "-".join(parts[:i])
                    cand_lang = "-".join(parts[i + 1 :])

                    if candidate_room_id is not None and cand_event_slug:
                        if cand_lang.isascii() and (
                            cand_lang == "floor"
                            or (_TRANSCRIPT_LANGUAGE_CODE_RE.match(cand_lang) and len(cand_lang) <= 10)
                        ):
                            parsed_room_id = candidate_room_id
                            event_slug = cand_event_slug
                            language_code = cand_lang
                            break

            if parsed_room_id is None or event_slug is None or language_code is None:
                return None

            booth_id = None
            if language_code != "floor":
                stmt_booth = (
                    select(DBBooth.id)
                    .join(Event)
                    .where(
                        Event.slug == event_slug,
                        DBBooth.room_id == parsed_room_id,
                        DBBooth.language_code == language_code,
                    )
                )
                booth_id = await session.scalar(stmt_booth)
                if booth_id is None:
                    return None
            else:
                stmt_room = (
                    select(Room.id)
                    .join(Event, Room.event_id == Event.id)
                    .where(Room.id == parsed_room_id, Event.slug == event_slug)
                )
                valid_room = await session.scalar(stmt_room)
                if valid_room is None:
                    return None

            segment = TranscriptSegment(
                room_id=parsed_room_id, booth_id=booth_id, language_code=language_code, text=text
            )
            session.add(segment)
            await session.flush()
            return segment.id
    except Exception as e:
        logger.error("Failed to save transcript segment: %s", e, exc_info=True)
        return None


# ---------------------------------------------------------------------------
# API Keys & Metrics (Embeddable B2B)
# ---------------------------------------------------------------------------


async def create_api_key(session: AsyncSession, event_id: int, name: str | None = None) -> tuple[EventAPIKey, str]:
    raw_secret = secrets.token_urlsafe(32)
    raw_key = f"vb_{raw_secret}"

    # HMAC-SHA256 hash for O(1) lookup
    key_hash = hmac.new(
        settings.effective_jwt_secret.encode("utf-8"), raw_key.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    # preview: vb_ + last 4 chars
    preview = f"vb_...{raw_key[-4:]}"

    api_key = EventAPIKey(event_id=event_id, name=name, preview=preview, key_hash=key_hash, active=True)
    session.add(api_key)
    await log_usage_metric(session, event_id, "api_key_created")
    await session.flush()
    return api_key, raw_key


async def get_api_keys_for_event(session: AsyncSession, event_id: int) -> list[EventAPIKey]:
    stmt = (
        select(EventAPIKey)
        .where(EventAPIKey.event_id == event_id, EventAPIKey.active.is_(True))
        .order_by(EventAPIKey.created_at.desc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def revoke_api_key(session: AsyncSession, key_id: int, event_id: int) -> bool:
    stmt = (
        update(EventAPIKey)
        .where(
            EventAPIKey.id == key_id,
            EventAPIKey.event_id == event_id,
            EventAPIKey.active.is_(True),
        )
        .values(active=False)
    )
    result = await session.execute(stmt)
    await session.flush()
    return result.rowcount == 1


async def verify_api_key(session: AsyncSession, raw_key: str) -> EventAPIKey | None:
    key_hash = hmac.new(
        settings.effective_jwt_secret.encode("utf-8"), raw_key.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    stmt = (
        select(EventAPIKey)
        .where(EventAPIKey.key_hash == key_hash, EventAPIKey.active)
        .options(selectinload(EventAPIKey.event))
    )
    result = await session.execute(stmt)
    key = result.scalar_one_or_none()
    if key:
        await log_usage_metric(session, key.event_id, "api_key_verified")
    return key


async def log_usage_metric(session: AsyncSession, event_id: int, metric_name: str, value: int = 1) -> None:
    metric = UsageMetric(event_id=event_id, metric_name=metric_name, value=value)
    session.add(metric)
    await session.flush()


async def get_booth_language_name(booth_id: str) -> str | None:
    """Resolve the real language name for a booth_id from the database.

    Returns ``None`` if the booth is not found in the database or if
    ``booth_id`` cannot be parsed. Callers must handle ``None`` explicitly
    rather than assuming a default language.
    """
    from sqlalchemy import select

    from portal.booth_identity import parse_booth_id
    from portal.models import DBBooth, Event

    try:
        event_slug, room_id, language_code = parse_booth_id(booth_id)
    except ValueError:
        return None

    try:
        async with get_session() as db_session:
            stmt = (
                select(DBBooth.language_name)
                .join(Event)
                .where(Event.slug == event_slug, DBBooth.room_id == room_id, DBBooth.language_code == language_code)
            )
            res = await db_session.scalar(stmt)
            if res:
                return res
    except Exception as exc:
        logger.warning("Database error while resolving language for booth '%s': %s", booth_id, exc, exc_info=True)
        return None
    return None


async def create_meeting_report(session: AsyncSession, **fields: object) -> MeetingReport:
    report = MeetingReport(**fields)
    session.add(report)
    await session.flush()
    return report


async def list_meeting_reports(session: AsyncSession, room_id: int, limit: int = 50) -> list[MeetingReport]:
    result = await session.scalars(
        select(MeetingReport)
        .where(MeetingReport.room_id == room_id)
        .order_by(MeetingReport.created_at.desc(), MeetingReport.id.desc())
        .limit(limit)
    )
    return list(result.all())


async def get_meeting_report(session: AsyncSession, report_id: int) -> MeetingReport | None:
    return await session.get(MeetingReport, report_id)
