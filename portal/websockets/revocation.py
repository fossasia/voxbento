from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from portal.booth_identity import make_booth_id
from portal.globals import booths
from portal.models import DBBooth
from portal.transcription.worker import stop_transcription_worker
from portal.websockets.manager import REASON_MEMBERSHIP_REMOVED, manager

logger = logging.getLogger(__name__)


async def revoke_membership_push(
    session: AsyncSession,
    *,
    user_id: int,
    level: str,
    target_id: int,
) -> None:
    """Push-revoke active WebSocket sessions for *user_id* in all booths affected by *level* and *target_id*."""
    affected_booth_ids: list[str] = []

    if level == "booth":
        stmt = select(DBBooth).options(joinedload(DBBooth.event)).where(DBBooth.id == target_id)
        booth = (await session.scalars(stmt)).first()
        if booth is not None and booth.event is not None:
            bid = make_booth_id(booth.event.slug, booth.room_id, booth.language_code)
            affected_booth_ids.append(bid)
    elif level == "room":
        stmt = select(DBBooth).options(joinedload(DBBooth.event)).where(DBBooth.room_id == target_id)
        booths = (await session.scalars(stmt)).all()
        for b in booths:
            if b.event is not None:
                bid = make_booth_id(b.event.slug, b.room_id, b.language_code)
                affected_booth_ids.append(bid)
    elif level == "event":
        stmt = select(DBBooth).options(joinedload(DBBooth.event)).where(DBBooth.event_id == target_id)
        booths = (await session.scalars(stmt)).all()
        for b in booths:
            if b.event is not None:
                bid = make_booth_id(b.event.slug, b.room_id, b.language_code)
                affected_booth_ids.append(bid)

    for booth_id in affected_booth_ids:
        try:
            await manager.close_user_sessions(user_id, booth_id=booth_id, reason=REASON_MEMBERSHIP_REMOVED)
        except Exception:
            logger.exception("Failed to close user %d sessions for booth %s", user_id, booth_id)


async def revoke_booths_for_deleted_entity(
    session: AsyncSession,
    *,
    level: str,
    target_id: int,
) -> None:
    """Close all sessions in booths affected by the deletion of an event, room, or booth."""
    affected_booth_ids: list[str] = []

    if level == "booth":
        stmt = select(DBBooth).options(joinedload(DBBooth.event)).where(DBBooth.id == target_id)
        booth = (await session.scalars(stmt)).first()
        if booth is not None and booth.event is not None:
            bid = make_booth_id(booth.event.slug, booth.room_id, booth.language_code)
            affected_booth_ids.append(bid)
    elif level == "room":
        stmt = select(DBBooth).options(joinedload(DBBooth.event)).where(DBBooth.room_id == target_id)
        booths = (await session.scalars(stmt)).all()
        for b in booths:
            if b.event is not None:
                bid = make_booth_id(b.event.slug, b.room_id, b.language_code)
                affected_booth_ids.append(bid)
    elif level == "event":
        stmt = select(DBBooth).options(joinedload(DBBooth.event)).where(DBBooth.event_id == target_id)
        booths = (await session.scalars(stmt)).all()
        for b in booths:
            if b.event is not None:
                bid = make_booth_id(b.event.slug, b.room_id, b.language_code)
                affected_booth_ids.append(bid)

    for booth_id in affected_booth_ids:
        try:
            await manager.close_booth_sessions(booth_id)
        except Exception:
            logger.exception("Failed to close booth %s sessions on %s deletion", booth_id, level)


async def end_deleted_booths(keys: Iterable[tuple[str, int, str]], *, cleared: asyncio.Event | None = None) -> None:
    """Close the sockets of booths whose rows were just deleted, stop their captions and drop their live state.

    The worker and the live state are in memory, not in the deleted rows. Left there, the worker keeps its
    slot until a restart, and a booth added back with the same language comes back live with the old chat.
    """
    keys = list(keys)
    # Close a booth's sockets before dropping it, so none of them can join it back into memory. Clear every
    # booth before any worker's shutdown yields: a booth added back meanwhile keeps its own state, and a stop
    # cut short leaves no saved state behind to restore.
    # Clean up every booth even if one fails; raise the first error at the end.
    first_error: Exception | None = None
    try:
        for event_slug, room_id, language_code in keys:
            booth_id = make_booth_id(event_slug, room_id, language_code)
            try:
                await manager.close_booth_sessions(booth_id)
            except Exception as exc:
                logger.exception("Failed to close the sessions of deleted booth %s", booth_id)
                first_error = first_error or exc
            try:
                await booths.remove_booth(event_slug, room_id, language_code)
            except Exception as exc:
                logger.exception("Failed to drop the live state of deleted booth %s", booth_id)
                first_error = first_error or exc
    finally:
        if cleared is not None:
            cleared.set()
    for event_slug, room_id, language_code in keys:
        booth_id = make_booth_id(event_slug, room_id, language_code)
        try:
            await stop_transcription_worker(booth_id)
        except Exception as exc:
            logger.exception("Failed to stop the captions worker of deleted booth %s", booth_id)
            first_error = first_error or exc
    if first_error is not None:
        raise first_error


DELETED_BOOTH_CLEANUP_TIMEOUT_S = 10.0
# Keeps background cleanups referenced until they finish.
_cleanup_tasks: set[asyncio.Task[None]] = set()


async def _end_deleted_booths_logged(keys: list[tuple[str, int, str]], cleared: asyncio.Event) -> None:
    try:
        await end_deleted_booths(keys, cleared=cleared)
    except Exception:
        logger.exception("Cleanup of deleted booths %s did not finish cleanly", keys)


async def finish_deleted_booths(
    keys: Iterable[tuple[str, int, str]], *, timeout: float = DELETED_BOOTH_CLEANUP_TIMEOUT_S
) -> None:
    """Run end_deleted_booths in a shielded task; only the worker stops may outlast *timeout* seconds."""
    keys = list(keys)
    if not keys:
        return
    cleared = asyncio.Event()
    task = asyncio.create_task(_end_deleted_booths_logged(keys, cleared))
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)
    # Never answer before the booths leave memory, so a booth recreated afterwards keeps its state.
    await asyncio.shield(cleared.wait())
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        logger.warning(
            "Cleanup of deleted booths %s is taking over %.0fs; it continues in the background", keys, timeout
        )
