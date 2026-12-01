"""Keep transcript segments when their booth is removed (#1364).

transcript_segments.booth_id switches from ON DELETE CASCADE to ON DELETE SET NULL, so
removing a booth no longer deletes the transcript and translations it recorded. Readers
select segments by (room_id, language_code), so the kept rows stay reachable.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "051"
down_revision = "050"
branch_labels = None
depends_on = None

TABLE = "transcript_segments"
FK_NAME = "fk_transcript_segments_booth_id_booths"
# SQLite foreign keys have no name; batch mode names the reflected one with this convention.
SQLITE_NAMING = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}


def _booth_fk_name() -> str | None:
    for fk in sa.inspect(op.get_bind()).get_foreign_keys(TABLE):
        if fk["referred_table"] == "booths" and fk["constrained_columns"] == ["booth_id"]:
            return fk["name"]
    return None


def _set_booth_fk(ondelete: str) -> None:
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(TABLE, naming_convention=SQLITE_NAMING) as batch_op:
            batch_op.drop_constraint(FK_NAME, type_="foreignkey")
            batch_op.create_foreign_key(FK_NAME, "booths", ["booth_id"], ["id"], ondelete=ondelete)
        return
    existing = _booth_fk_name()
    if existing:
        op.drop_constraint(existing, TABLE, type_="foreignkey")
    op.create_foreign_key(FK_NAME, TABLE, "booths", ["booth_id"], ["id"], ondelete=ondelete)


def upgrade() -> None:
    _set_booth_fk("SET NULL")


def downgrade() -> None:
    _set_booth_fk("CASCADE")
