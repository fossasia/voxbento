"""Persistent row sets for paginated transcript exports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import and_, delete, func, insert, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from portal.models import (
    TranscriptExportSnapshot,
    TranscriptExportSnapshotItem,
    TranscriptSegment,
    TranscriptTranslation,
    utc_now,
)

SNAPSHOT_LIFETIME = timedelta(hours=1)


@dataclass(frozen=True)
class SnapshotCursor:
    snapshot_id: str
    position: int

    def encode(self) -> str:
        return f"s1:{self.snapshot_id}:{self.position}"


def parse_snapshot_cursor(value: str) -> SnapshotCursor | None:
    if not value.startswith("s1:"):
        return None
    parts = value.split(":")
    if len(parts) != 3 or len(parts[1]) != 32 or not parts[2].isascii() or not parts[2].isdigit():
        raise ValueError("Invalid export snapshot cursor")
    try:
        snapshot_id = UUID(hex=parts[1]).hex
        position = int(parts[2])
    except ValueError as exc:
        raise ValueError("Invalid export snapshot cursor") from exc
    if not 1 <= position <= 2**63 - 1:
        raise ValueError("Invalid export snapshot cursor")
    return SnapshotCursor(snapshot_id, position)


def normalize_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def create_snapshot(
    db: AsyncSession,
    *,
    event_id: int,
    room_id: int,
    language_code: str,
    target_lang: str | None,
    conditions: list[ColumnElement[bool]],
) -> str:
    now = utc_now()
    expired_ids = select(TranscriptExportSnapshot.id).where(TranscriptExportSnapshot.expires_at <= now)
    await db.execute(
        delete(TranscriptExportSnapshotItem).where(TranscriptExportSnapshotItem.snapshot_id.in_(expired_ids))
    )
    await db.execute(delete(TranscriptExportSnapshot).where(TranscriptExportSnapshot.expires_at <= now))

    snapshot_id = uuid4().hex
    db.add(
        TranscriptExportSnapshot(
            id=snapshot_id,
            event_id=event_id,
            room_id=room_id,
            language_code=language_code,
            target_lang=target_lang,
            expires_at=now + SNAPSHOT_LIFETIME,
        )
    )
    await db.flush()

    source = select(
        literal(snapshot_id),
        func.row_number().over(order_by=(TranscriptSegment.created_at, TranscriptSegment.id)),
        TranscriptSegment.id,
        TranscriptTranslation.text if target_lang else TranscriptSegment.text,
        TranscriptSegment.created_at,
    ).where(*conditions)
    if target_lang:
        source = source.join(TranscriptTranslation, TranscriptTranslation.segment_id == TranscriptSegment.id).where(
            TranscriptTranslation.language_code == target_lang
        )

    await db.execute(
        insert(TranscriptExportSnapshotItem).from_select(
            ["snapshot_id", "position", "segment_id", "text", "created_at"], source
        )
    )
    return snapshot_id


async def get_snapshot(db: AsyncSession, cursor: SnapshotCursor) -> TranscriptExportSnapshot | None:
    return await db.scalar(select(TranscriptExportSnapshot).where(TranscriptExportSnapshot.id == cursor.snapshot_id))


async def read_snapshot_page(
    db: AsyncSession,
    cursor: SnapshotCursor,
    limit: int | None,
    *,
    after_at: datetime | None = None,
    before_at: datetime | None = None,
    after_id: int | None = None,
) -> tuple[list[TranscriptExportSnapshotItem], bool]:
    stmt = (
        select(TranscriptExportSnapshotItem)
        .where(
            TranscriptExportSnapshotItem.snapshot_id == cursor.snapshot_id,
            TranscriptExportSnapshotItem.position > cursor.position,
        )
        .order_by(TranscriptExportSnapshotItem.position)
    )
    if after_at is not None and after_id is not None:
        stmt = stmt.where(
            or_(
                TranscriptExportSnapshotItem.created_at > after_at,
                and_(
                    TranscriptExportSnapshotItem.created_at == after_at,
                    TranscriptExportSnapshotItem.segment_id > after_id,
                ),
            )
        )
    elif after_at is not None:
        stmt = stmt.where(TranscriptExportSnapshotItem.created_at > after_at)
    elif after_id is not None:
        stmt = stmt.where(TranscriptExportSnapshotItem.segment_id > after_id)
    if before_at is not None:
        stmt = stmt.where(TranscriptExportSnapshotItem.created_at < before_at)
    if limit is not None:
        stmt = stmt.limit(limit + 1)
    rows = list((await db.scalars(stmt)).all())
    return (rows[:limit], True) if limit is not None and len(rows) > limit else (rows, False)
