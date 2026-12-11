"""Index transcript segments for export and booth cascades (#1033)."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "050"
down_revision = "049"
branch_labels = None
depends_on = None

ROOM_LANGUAGE_CREATED = "ix_transcript_segments_room_language_created"
BOOTH_ID = "ix_transcript_segments_booth_id"


def _existing() -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("transcript_segments")}


def upgrade() -> None:
    existing = _existing()
    if ROOM_LANGUAGE_CREATED not in existing:
        op.create_index(ROOM_LANGUAGE_CREATED, "transcript_segments", ["room_id", "language_code", "created_at", "id"])
    if BOOTH_ID not in existing:
        op.create_index(BOOTH_ID, "transcript_segments", ["booth_id"])


def downgrade() -> None:
    existing = _existing()
    if BOOTH_ID in existing:
        op.drop_index(BOOTH_ID, table_name="transcript_segments")
    if ROOM_LANGUAGE_CREATED in existing:
        op.drop_index(ROOM_LANGUAGE_CREATED, table_name="transcript_segments")
