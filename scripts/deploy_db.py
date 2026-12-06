"""Database checks for scripts/deploy.sh, run inside a portal container.

deploy.sh pipes this file to ``.venv/bin/python -`` in the portal image, so it must
work on any portal image: it reads tables with plain SQL instead of portal.models,
and uses only portal.config for the database URL.

Commands (each prints one JSON object):

  live-booths         booths with something live, from booth_live_state
  schema              the database's Alembic revision and whether this image knows it
  backup PATH [U:G]   SQLite online backup to PATH, owned by U:G when given
  restore PATH        replace the SQLite database with PATH (portal must be stopped)

Exit codes: 0 ok, 2 usage, 3 the image does not know the database revision,
4 the backup or restore failed its integrity check.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

# booth_recovery refreshes live rows every 60 s; a row older than three beats
# belongs to a portal that is no longer running, so nothing is live there.
LIVE_MAX_AGE = timedelta(seconds=180)


def database_url() -> str:
    from portal.config import settings

    return settings.database_url


def sqlite_path(url: str) -> Path | None:
    """The database file for a SQLite URL, None for any other database."""
    parsed = make_url(url)
    if not parsed.drivername.startswith("sqlite") or not parsed.database or parsed.database == ":memory:":
        return None
    return Path(parsed.database)


def _aware(value: datetime | str) -> datetime:
    """SQLite returns stored times as naive UTC strings."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


async def _read(url: str, table: str, query: str) -> list[tuple] | None:
    """Rows of ``query``, or None when ``table`` does not exist yet."""
    path = sqlite_path(url)
    if path is not None and not path.exists():
        return None
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            exists = await conn.run_sync(lambda sync: inspect(sync).has_table(table))
            if not exists:
                return None
            return [tuple(row) for row in (await conn.execute(text(query))).all()]
    finally:
        await engine.dispose()


async def live_booths(url: str, now: datetime) -> list[str]:
    rows = await _read(url, "booth_live_state", "SELECT booth_id, updated_at FROM booth_live_state")
    cutoff = now - LIVE_MAX_AGE
    return sorted(booth_id for booth_id, updated_at in rows or [] if _aware(updated_at) >= cutoff)


async def current_revision(url: str) -> str | None:
    rows = await _read(url, "alembic_version", "SELECT version_num FROM alembic_version")
    return rows[0][0] if rows else None


def schema(current: str | None, script_location: str = "alembic") -> dict:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config()
    config.set_main_option("script_location", script_location)
    scripts = ScriptDirectory.from_config(config)
    head = scripts.get_current_head()
    known = current is None or current in {rev.revision for rev in scripts.walk_revisions()}
    return {"current": current, "head": head, "known": known}


def _integrity_ok(path: Path) -> bool:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def backup(url: str, dest: Path, owner: str | None) -> dict:
    """Copy the live SQLite database to ``dest`` while the portal keeps running."""
    source = sqlite_path(url)
    if source is None:
        return {"backup": None, "reason": "not a SQLite database"}
    if not source.exists():
        return {"backup": None, "reason": "no database yet"}
    partial = dest.with_name(dest.name + ".partial")
    src = sqlite3.connect(source)
    dst = sqlite3.connect(partial)
    try:
        src.backup(dst)
        # The copy inherits WAL mode. A rollback reads it from a read-only mount,
        # where a WAL file cannot be opened, so store it with a plain journal.
        dst.execute("PRAGMA journal_mode=DELETE")
    finally:
        dst.close()
        src.close()
    if not _integrity_ok(partial):
        partial.unlink()
        raise IntegrityError(f"backup of {source} failed its integrity check")
    os.chmod(partial, 0o600)
    if owner:
        uid, gid = (int(part) for part in owner.split(":"))
        os.chown(partial, uid, gid)
    partial.rename(dest)
    return {"backup": str(dest)}


def restore(url: str, src_path: Path) -> dict:
    """Overwrite the SQLite database with a backup. The portal must be stopped."""
    target = sqlite_path(url)
    if target is None:
        raise IntegrityError("restore only supports SQLite")
    if not src_path.is_file() or not _integrity_ok(src_path):
        raise IntegrityError(f"{src_path} is missing or failed its integrity check")
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        # Fold the restored pages into the main file so no stale WAL frames survive.
        dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        dst.close()
        src.close()
    if not _integrity_ok(target):
        raise IntegrityError(f"{target} failed its integrity check after the restore")
    return {"restored": str(src_path)}


class IntegrityError(Exception):
    pass


def main(argv: list[str]) -> int:
    command, args = (argv[0], argv[1:]) if argv else ("", [])
    try:
        if command == "live-booths" and not args:
            result: dict = {"live": asyncio.run(live_booths(database_url(), datetime.now(timezone.utc)))}
        elif command == "schema" and not args:
            result = schema(asyncio.run(current_revision(database_url())))
        elif command == "backup" and len(args) in (1, 2):
            result = backup(database_url(), Path(args[0]), args[1] if len(args) == 2 else None)
        elif command == "restore" and len(args) == 1:
            result = restore(database_url(), Path(args[0]))
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except IntegrityError as exc:
        print(json.dumps({"error": str(exc)}))
        return 4
    print(json.dumps(result))
    return 3 if command == "schema" and not result["known"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
