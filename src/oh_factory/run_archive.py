"""Operator annotations for dashboard history; never change execution evidence."""

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ConfigError


def archive_run(path, job_id, resolved_by, reason):
    try:
        url = urlsplit(resolved_by)
    except ValueError as exc:
        raise ConfigError("invalid archive resolution URL") from exc
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or len(resolved_by) > 2048 or not reason.strip() or len(reason) > 2048):
        raise ConfigError("archive requires a credential-free HTTPS resolution URL and a short reason")
    # Open only an existing database, without StateStore's execution migrations.
    with closing(sqlite3.connect(Path(path).expanduser().resolve().as_uri() + "?mode=rw", uri=True)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "runs" not in tables:
                raise ConfigError("database has no run records to archive")
            row = db.execute("SELECT status FROM runs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise ConfigError(f"unknown run {job_id!r}")
            active = row[0] == "running"
            if "leases" in tables:
                active |= bool(db.execute("SELECT 1 FROM leases WHERE job_id=? AND expires>?",
                                          (job_id, time.time())).fetchone())
            if "stages" in tables:
                active |= bool(db.execute("SELECT 1 FROM stages WHERE job_id=? AND status='running'",
                                          (job_id,)).fetchone())
            if active:
                raise ConfigError("cannot archive an active run; stop it before archiving")
            db.execute("CREATE TABLE IF NOT EXISTS run_archives (job_id TEXT PRIMARY KEY, "
                       "resolved_by TEXT NOT NULL, reason TEXT NOT NULL, archived_at REAL NOT NULL)")
            db.execute("INSERT INTO run_archives VALUES (?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET "
                       "resolved_by=excluded.resolved_by, reason=excluded.reason, archived_at=excluded.archived_at",
                       (job_id, resolved_by, reason.strip(), time.time()))
