"""scripts/deploy_db.py against real SQLite databases and the repository's Alembic history."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "deploy_db.py"

spec = importlib.util.spec_from_file_location("deploy_db", SCRIPT)
deploy_db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy_db)

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path}"


def make_db(path: Path, *, wal: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE booth_live_state (booth_id TEXT PRIMARY KEY, updated_at DATETIME)")
    conn.execute("CREATE TABLE alembic_version (version_num TEXT)")
    conn.commit()
    return conn


def head_revision() -> str:
    return deploy_db.schema(None, str(ROOT / "alembic"))["head"]


def test_sqlite_path_only_for_file_databases(tmp_path: Path) -> None:
    assert deploy_db.sqlite_path(url(tmp_path / "a.db")) == tmp_path / "a.db"
    assert deploy_db.sqlite_path("sqlite+aiosqlite:///./interpretation.db") == Path("interpretation.db")
    assert deploy_db.sqlite_path("sqlite+aiosqlite://") is None
    assert deploy_db.sqlite_path("sqlite+aiosqlite:///:memory:") is None
    assert deploy_db.sqlite_path("postgresql+asyncpg://u:p@db/voxbento") is None


def test_live_booths_reads_only_fresh_rows(tmp_path: Path) -> None:
    db = tmp_path / "live.db"
    conn = make_db(db)
    rows = [
        # SQLite stores the portal's UTC times without a zone, as text.
        ("b-fresh", (NOW - timedelta(seconds=30)).replace(tzinfo=None).isoformat(sep=" ")),
        ("a-edge", (NOW - deploy_db.LIVE_MAX_AGE).isoformat()),
        ("c-stale", (NOW - deploy_db.LIVE_MAX_AGE - timedelta(seconds=1)).replace(tzinfo=None).isoformat(sep=" ")),
    ]
    conn.executemany("INSERT INTO booth_live_state VALUES (?, ?)", rows)
    conn.commit()
    conn.close()
    assert asyncio.run(deploy_db.live_booths(url(db), NOW)) == ["a-edge", "b-fresh"]


def test_live_booths_is_empty_without_a_database_or_table(tmp_path: Path) -> None:
    assert asyncio.run(deploy_db.live_booths(url(tmp_path / "missing.db"), NOW)) == []
    assert not (tmp_path / "missing.db").exists()
    sqlite3.connect(tmp_path / "empty.db").close()
    assert asyncio.run(deploy_db.live_booths(url(tmp_path / "empty.db"), NOW)) == []


def test_live_booths_accepts_aware_datetimes() -> None:
    assert deploy_db._aware(NOW) is NOW
    assert deploy_db._aware(datetime(2026, 1, 1)) == datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_schema_knows_the_repository_revisions(tmp_path: Path) -> None:
    alembic = str(ROOT / "alembic")
    head = head_revision()
    assert head
    db = tmp_path / "schema.db"
    conn = make_db(db)
    assert asyncio.run(deploy_db.current_revision(url(db))) is None
    conn.execute("INSERT INTO alembic_version VALUES (?)", (head,))
    conn.commit()
    conn.close()
    current = asyncio.run(deploy_db.current_revision(url(db)))
    assert deploy_db.schema(current, alembic) == {"current": head, "head": head, "known": True}
    assert deploy_db.schema("001", alembic)["known"] is True
    assert deploy_db.schema("999_from_a_newer_release", alembic)["known"] is False
    assert deploy_db.schema(None, alembic)["known"] is True
    assert asyncio.run(deploy_db.current_revision(url(tmp_path / "none.db"))) is None


def test_backup_copies_a_live_wal_database(tmp_path: Path) -> None:
    db = tmp_path / "live.db"
    conn = make_db(db)
    conn.execute("INSERT INTO alembic_version VALUES ('053')")
    conn.commit()
    # An open writer with frames still in the WAL, like the running portal.
    writer = sqlite3.connect(db)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO booth_live_state VALUES ('in-wal', '2026-12-06 12:00:00')")
    writer.commit()
    assert (tmp_path / "live.db-wal").stat().st_size > 0
    dest = tmp_path / "backups" / "pre-deploy.db"
    dest.parent.mkdir()
    owner = f"{os.getuid()}:{os.getgid()}"
    assert deploy_db.backup(url(db), dest, owner) == {"backup": str(dest)}
    writer.close()
    conn.close()
    assert dest.stat().st_mode & 0o777 == 0o600
    # Only the backup itself: no .partial, -wal or -shm files left behind.
    assert sorted(path.name for path in dest.parent.iterdir()) == ["pre-deploy.db"]
    # Byte 18 is 1 for a rollback journal and 2 for WAL.
    assert dest.read_bytes()[18] == 1
    copy = sqlite3.connect(dest)
    assert copy.execute("SELECT booth_id FROM booth_live_state").fetchall() == [("in-wal",)]
    assert copy.execute("SELECT version_num FROM alembic_version").fetchall() == [("053",)]
    copy.close()


def test_backup_skips_what_it_cannot_copy(tmp_path: Path) -> None:
    dest = tmp_path / "out.db"
    assert deploy_db.backup("postgresql+asyncpg://u:p@db/x", dest, None) == {
        "backup": None,
        "reason": "not a SQLite database",
    }
    assert deploy_db.backup(url(tmp_path / "missing.db"), dest, None) == {"backup": None, "reason": "no database yet"}
    assert not dest.exists()


def test_backup_that_fails_its_integrity_check_is_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "live.db"
    make_db(db).close()
    monkeypatch.setattr(deploy_db, "_integrity_ok", lambda path: False)
    with pytest.raises(deploy_db.IntegrityError):
        deploy_db.backup(url(db), tmp_path / "out.db", None)
    assert not (tmp_path / "out.db").exists()
    assert not (tmp_path / "out.db.partial").exists()


def test_restore_replaces_the_database_and_its_wal(tmp_path: Path) -> None:
    db = tmp_path / "live.db"
    conn = make_db(db)
    conn.execute("INSERT INTO alembic_version VALUES ('053')")
    conn.commit()
    deploy_db.backup(url(db), tmp_path / "snapshot.db", None)
    # The failed release migrated and wrote more, some of it still in the WAL.
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("UPDATE alembic_version SET version_num = '054'")
    conn.execute("CREATE TABLE added_by_054 (id INTEGER)")
    conn.commit()
    conn.close()
    assert deploy_db.restore(url(db), tmp_path / "snapshot.db") == {"restored": str(tmp_path / "snapshot.db")}
    check = sqlite3.connect(db)
    assert check.execute("SELECT version_num FROM alembic_version").fetchall() == [("053",)]
    assert check.execute("SELECT name FROM sqlite_master WHERE name = 'added_by_054'").fetchall() == []
    check.close()


def test_restore_reads_a_backup_from_a_read_only_directory(tmp_path: Path) -> None:
    """The rollback mounts the backups read-only."""
    db = tmp_path / "live.db"
    conn = make_db(db)
    conn.execute("INSERT INTO alembic_version VALUES ('053')")
    conn.commit()
    backups = tmp_path / "backups"
    backups.mkdir()
    deploy_db.backup(url(db), backups / "snapshot.db", None)
    conn.execute("UPDATE alembic_version SET version_num = '054'")
    conn.commit()
    conn.close()
    backups.chmod(0o555)
    try:
        assert deploy_db.restore(url(db), backups / "snapshot.db") == {"restored": str(backups / "snapshot.db")}
    finally:
        backups.chmod(0o755)
    assert sorted(path.name for path in backups.iterdir()) == ["snapshot.db"]
    check = sqlite3.connect(db)
    assert check.execute("SELECT version_num FROM alembic_version").fetchall() == [("053",)]
    assert check.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    check.close()


def test_restore_refuses_bad_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "live.db"
    make_db(db).close()
    with pytest.raises(deploy_db.IntegrityError, match="only supports SQLite"):
        deploy_db.restore("postgresql+asyncpg://u:p@db/x", db)
    with pytest.raises(deploy_db.IntegrityError, match="missing"):
        deploy_db.restore(url(db), tmp_path / "missing.db")
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
    with pytest.raises(sqlite3.DatabaseError):
        deploy_db.restore(url(db), garbage)
    deploy_db.backup(url(db), tmp_path / "good.db", None)
    calls = iter([True, False])
    monkeypatch.setattr(deploy_db, "_integrity_ok", lambda path: next(calls))
    with pytest.raises(deploy_db.IntegrityError, match="after the restore"):
        deploy_db.restore(url(db), tmp_path / "good.db")


def test_main_commands_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "live.db"
    conn = make_db(db)
    conn.execute("INSERT INTO alembic_version VALUES ('999_unknown')")
    conn.execute("INSERT INTO booth_live_state VALUES ('stale', '2000-01-01 00:00:00')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(deploy_db, "database_url", lambda: url(db))
    monkeypatch.chdir(ROOT)

    def run(*argv: str) -> tuple[int, str]:
        code = deploy_db.main(list(argv))
        return code, capsys.readouterr().out

    assert run("live-booths") == (0, '{"live": []}\n')
    code, out = run("schema")
    assert code == 3
    assert json.loads(out) == {"current": "999_unknown", "head": head_revision(), "known": False}
    code, out = run("backup", str(tmp_path / "b.db"))
    assert code == 0 and json.loads(out) == {"backup": str(tmp_path / "b.db")}
    assert run("restore", str(tmp_path / "b.db"))[0] == 0
    code, out = run("restore", str(tmp_path / "missing.db"))
    assert code == 4 and "missing" in json.loads(out)["error"]
    for argv in ([], ["nope"], ["live-booths", "x"], ["backup"], ["backup", "a", "b", "c"], ["restore"]):
        assert run(*argv)[0] == 2


def test_database_url_comes_from_portal_settings() -> None:
    from portal.config import settings

    assert deploy_db.database_url() == settings.database_url


def test_script_entry_point_exits_with_main_status(monkeypatch: pytest.MonkeyPatch) -> None:
    import runpy

    monkeypatch.setattr(sys, "argv", ["deploy_db.py"])
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert exited.value.code == 2


def test_runs_from_stdin_like_deploy_sh(tmp_path: Path) -> None:
    """deploy.sh runs `python - <command> < deploy_db.py` in the portal image's /app."""
    db = tmp_path / "live.db"
    conn = make_db(db)
    fresh = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
    conn.execute("INSERT INTO booth_live_state VALUES ('room-1/de', ?)", (fresh,))
    conn.execute("INSERT INTO alembic_version VALUES (?)", (head_revision(),))
    conn.commit()
    conn.close()
    env = {**os.environ, "DATABASE_URL": url(db)}

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-", *argv],
            stdin=SCRIPT.open(),
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    live = run("live-booths")
    assert live.returncode == 0, live.stderr
    assert json.loads(live.stdout) == {"live": ["room-1/de"]}
    schema = run("schema")
    assert schema.returncode == 0, schema.stderr
    assert json.loads(schema.stdout)["known"] is True
    assert run().returncode == 2
