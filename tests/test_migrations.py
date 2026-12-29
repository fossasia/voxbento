"""Alembic migrations stay runnable on the SQLite versions users actually have."""

from __future__ import annotations

import importlib.util
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from types import ModuleType

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event

VERSIONS_DIR = Path(__file__).resolve().parent.parent / "alembic" / "versions"


def _load_migration(filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_under_test", VERSIONS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(db_path: str, table: str) -> dict[str, sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1]: row for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def _run(db_path: str, func, statements: list[str] | None = None) -> None:
    """Run a migration function and optionally record every SQL statement it emits."""
    engine = create_engine(f"sqlite:///{db_path}")
    if statements is not None:

        def _record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", _record)
    try:
        with engine.connect() as sa_conn:
            with Operations.context(MigrationContext.configure(sa_conn)):
                func()
            sa_conn.commit()
    finally:
        engine.dispose()


def _create_pre_018_users(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email VARCHAR(320) NOT NULL,
                display_name VARCHAR(200) NOT NULL,
                password_hash VARCHAR(200) NOT NULL,
                is_admin BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME
            )
            """
        )
        conn.execute("CREATE UNIQUE INDEX ix_users_email ON users (email)")
        conn.execute("INSERT INTO users (email, display_name, password_hash) VALUES ('ada@example.org', 'Ada', 'hash')")
        conn.commit()
    finally:
        conn.close()


def test_migration_018_alters_password_hash_on_sqlite():
    """Migration 018 must not emit ALTER COLUMN (#671).

    ``op.alter_column`` renders ``ALTER TABLE ... ALTER COLUMN ... DROP NOT NULL``,
    which SQLite only understands from 3.53.0 onwards. Batch mode recreates the
    table instead, so the migration runs on any supported SQLite build. The
    statement assertion keeps this covered even when the test suite itself runs
    on a newer SQLite, where the plain ALTER would silently succeed.
    """
    migration = _load_migration("018_add_authtoken_and_user_email_verified.py")

    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        _create_pre_018_users(db_path)

        statements: list[str] = []
        _run(db_path, migration.upgrade, statements)

        offenders = [s for s in statements if "ALTER COLUMN" in s.upper()]
        assert not offenders, f"upgrade must not ALTER COLUMN on SQLite: {offenders}"

        columns = _columns(db_path, "users")
        assert "email_verified" in columns
        assert columns["password_hash"][3] == 0, "password_hash should accept NULL after 018"

        conn = sqlite3.connect(db_path)
        try:
            # Batch mode recreates the table; the unique index and the row must survive.
            indexes = {row[1]: row[2] for row in conn.execute("PRAGMA index_list(users)")}
            assert indexes.get("ix_users_email") == 1, "email index must stay unique after the table recreate"
            assert [row[2] for row in conn.execute("PRAGMA index_info(ix_users_email)")] == ["email"]
            assert conn.execute("SELECT password_hash FROM users").fetchone() == ("hash",)
        finally:
            conn.close()

        _run(db_path, migration.downgrade)

        columns = _columns(db_path, "users")
        assert "email_verified" not in columns
        assert columns["password_hash"][3] == 1, "password_hash should be NOT NULL again after downgrade"
    finally:
        os.unlink(db_path)


def test_migration_018_downgrade_backfills_passwordless_accounts():
    """Downgrading 018 must not fail because an account has no password.

    Upgrading makes ``password_hash`` nullable, and passwordless accounts created
    afterwards keep NULL there. Rolling back restores NOT NULL, so the downgrade
    has to give those rows an unusable hash instead of aborting the migration.
    """
    migration = _load_migration("018_add_authtoken_and_user_email_verified.py")

    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        _create_pre_018_users(db_path)
        _run(db_path, migration.upgrade)

        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO users (email, display_name, password_hash) VALUES ('grace@example.org', 'Grace', NULL)"
            )
            conn.commit()
        finally:
            conn.close()

        _run(db_path, migration.downgrade)

        assert _columns(db_path, "users")["password_hash"][3] == 1
        conn = sqlite3.connect(db_path)
        try:
            hashes = dict(conn.execute("SELECT email, password_hash FROM users"))
        finally:
            conn.close()
        assert hashes["ada@example.org"] == "hash"
        assert hashes["grace@example.org"] == migration.UNUSABLE_PASSWORD_HASH
    finally:
        os.unlink(db_path)


def test_boolean_columns_use_portable_server_defaults() -> None:
    """PostgreSQL rejects integer defaults on boolean columns (#1248).

    SQLite accepts server_default="0"/"1", so only sa.true()/sa.false() keep the
    chain runnable on both databases.
    """
    integer_default = re.compile(r"""server_default=(?:sa\.text\(\s*)?["'][01]["']""")
    offenders = [
        f"{path.name}:{number}"
        for path in sorted(VERSIONS_DIR.glob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if "sa.Boolean()" in line and integer_default.search(line)
    ]
    assert not offenders, f"use sa.true()/sa.false() for Boolean server_default: {offenders}"


def _create_010_transcript_segments(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE transcript_segments (
                id INTEGER PRIMARY KEY,
                room_id INTEGER NOT NULL,
                booth_id INTEGER,
                language_code VARCHAR(10) NOT NULL,
                text TEXT NOT NULL,
                created_at DATETIME NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def _index_columns(db_path: str, table: str) -> dict[str, list[str]]:
    conn = sqlite3.connect(db_path)
    try:
        names = [row[1] for row in conn.execute(f"PRAGMA index_list({table})")]
        return {n: [r[2] for r in conn.execute(f"PRAGMA index_info({n})")] for n in names}
    finally:
        conn.close()


def test_050_indexes_transcript_segments_idempotently() -> None:
    migration = _load_migration("050_add_transcript_segment_indexes.py")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "t.db")
        _create_010_transcript_segments(db_path)

        _run(db_path, migration.upgrade)
        _run(db_path, migration.upgrade)
        assert _index_columns(db_path, "transcript_segments") == {
            migration.ROOM_LANGUAGE_CREATED: ["room_id", "language_code", "created_at", "id"],
            migration.BOOTH_ID: ["booth_id"],
        }

        _run(db_path, migration.downgrade)
        _run(db_path, migration.downgrade)
        assert _index_columns(db_path, "transcript_segments") == {}


def _create_050_booth_transcripts(db_path: str) -> None:
    """Booths, transcript segments (unnamed CASCADE booth FK, as 010 created it) and translations, with data."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE booths (id INTEGER PRIMARY KEY, language_code VARCHAR(10) NOT NULL);
            CREATE TABLE transcript_segments (
                id INTEGER NOT NULL,
                room_id INTEGER NOT NULL,
                booth_id INTEGER,
                language_code VARCHAR(10) NOT NULL,
                text TEXT NOT NULL,
                created_at DATETIME NOT NULL,
                PRIMARY KEY (id),
                FOREIGN KEY(booth_id) REFERENCES booths (id) ON DELETE CASCADE
            );
            CREATE INDEX ix_transcript_segments_booth_id ON transcript_segments (booth_id);
            CREATE TABLE transcript_translations (
                id INTEGER PRIMARY KEY,
                segment_id INTEGER NOT NULL REFERENCES transcript_segments (id) ON DELETE CASCADE,
                language_code VARCHAR(20) NOT NULL,
                text TEXT NOT NULL
            );
            INSERT INTO booths (id, language_code) VALUES (1, 'fr');
            INSERT INTO transcript_segments VALUES (1, 1, 1, 'fr', 'Bonjour', '2026-11-01 10:00:00');
            INSERT INTO transcript_translations VALUES (1, 1, 'en', 'Hello');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _booth_fk_ondelete(db_path: str) -> str:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("PRAGMA foreign_key_list(transcript_segments)").fetchall()
        return next(row[6] for row in rows if row[2] == "booths" and row[3] == "booth_id")
    finally:
        conn.close()


def test_051_keeps_transcripts_when_a_booth_is_deleted() -> None:
    migration = _load_migration("051_keep_transcripts_on_booth_delete.py")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "t.db")
        _create_050_booth_transcripts(db_path)

        _run(db_path, migration.upgrade)
        assert _booth_fk_ondelete(db_path) == "SET NULL"
        assert "ix_transcript_segments_booth_id" in _index_columns(db_path, "transcript_segments")

        conn = sqlite3.connect(db_path)
        try:
            # Rebuilding the table must not have cascaded into the stored translations.
            assert conn.execute("SELECT COUNT(*) FROM transcript_translations").fetchone() == (1,)
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("DELETE FROM booths WHERE id = 1")
            conn.commit()
            assert conn.execute("SELECT booth_id, language_code, text FROM transcript_segments").fetchall() == [
                (None, "fr", "Bonjour")
            ]
            assert conn.execute("SELECT text FROM transcript_translations").fetchall() == [("Hello",)]
        finally:
            conn.close()

        _run(db_path, migration.downgrade)
        assert _booth_fk_ondelete(db_path) == "CASCADE"


def test_056_round_trip_clears_report_transcript_membership(tmp_path: Path) -> None:
    db_path = str(tmp_path / "migration_056.db")
    migration = _load_migration("056_add_transcript_row_keys.py")
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE transcript_segments (
                id INTEGER PRIMARY KEY,
                text TEXT NOT NULL
            );
            CREATE TABLE transcript_translations (
                id INTEGER PRIMARY KEY,
                segment_id INTEGER NOT NULL REFERENCES transcript_segments(id),
                text TEXT NOT NULL
            );
            CREATE TABLE meeting_reports (
                id INTEGER PRIMARY KEY,
                transcript_row_ids JSON
            );
            """
        )
        _run(db_path, migration.upgrade)

        row_key = "1234567890abcdef1234567890abcdef"
        conn.execute(
            "INSERT INTO transcript_segments (id, text, row_key) VALUES (1, ?, ?)",
            ("Analyzed line.", row_key),
        )
        conn.executemany(
            "INSERT INTO meeting_reports (id, transcript_row_ids) VALUES (?, ?)",
            [(1, f'["{row_key}"]'), (2, None)],
        )
        conn.commit()

        null_status = "SELECT id, transcript_row_ids IS NULL FROM meeting_reports ORDER BY id"
        assert conn.execute(null_status).fetchall() == [(1, 0), (2, 1)]

        _run(db_path, migration.downgrade)
        assert conn.execute(null_status).fetchall() == [(1, 1), (2, 1)]

        _run(db_path, migration.upgrade)
        assert conn.execute(null_status).fetchall() == [(1, 1), (2, 1)]
    finally:
        conn.close()
