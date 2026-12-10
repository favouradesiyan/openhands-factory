"""SQLite state: one row per (job, stage) with profile, conversation and evidence."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    task TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS stages (
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    stage TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    profile TEXT NOT NULL,
    model TEXT,
    status TEXT NOT NULL,          -- pending | running | completed | blocked
    attempts INTEGER NOT NULL DEFAULT 0,
    conversation_id TEXT,
    evidence_id TEXT,
    output TEXT,
    error_code TEXT,
    error TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (job_id, stage)
);
CREATE TABLE IF NOT EXISTS attempts (
    job_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    conversation_id TEXT,
    outcome TEXT NOT NULL,
    detail TEXT,
    at REAL NOT NULL
);
"""


@dataclass
class StageRow:
    job_id: str
    stage: str
    seq: int
    role: str
    profile: str
    model: str | None
    status: str
    attempts: int
    conversation_id: str | None
    evidence_id: str | None
    output: str | None
    error_code: str | None
    error: str | None


class StateStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def seed_job(self, job_id: str, project: str, task: str, stages: list[dict]) -> None:
        """Idempotently create a job and its stage rows (existing rows untouched)."""
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO jobs VALUES (?,?,?,?)",
                (job_id, project, task, time.time()),
            )
            for seq, s in enumerate(stages):
                self.db.execute(
                    "INSERT OR IGNORE INTO stages (job_id, stage, seq, role, profile,"
                    " model, status, updated_at) VALUES (?,?,?,?,?,?, 'pending', ?)",
                    (job_id, s["stage"], seq, s["role"], s["profile"], s.get("model"),
                     time.time()),
                )

    def job(self, job_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()

    def stages(self, job_id: str) -> list[StageRow]:
        rows = self.db.execute(
            "SELECT * FROM stages WHERE job_id=? ORDER BY seq", (job_id,)
        ).fetchall()
        return [StageRow(**{k: r[k] for k in StageRow.__dataclass_fields__}) for r in rows]

    def reassign(self, job_id: str, stage: str, profile: str, model: str | None) -> None:
        """Pick up role changes from config for a stage that has not completed."""
        row = self.db.execute(
            "SELECT profile, model, status FROM stages WHERE job_id=? AND stage=?",
            (job_id, stage),
        ).fetchone()
        if row["status"] == "completed" or (row["profile"], row["model"]) == (profile, model):
            return
        with self.db:
            # Keep the old conversation in the attempt log; status must not show it
            # next to the new profile.
            self._log_attempt(
                job_id, stage, "reassigned",
                f"{row['profile']}/{row['model']} -> {profile}/{model}",
            )
            self.db.execute(
                "UPDATE stages SET profile=?, model=?, conversation_id=NULL"
                " WHERE job_id=? AND stage=?",
                (profile, model, job_id, stage),
            )

    def start_attempt(self, job_id: str, stage: str) -> int:
        with self.db:
            self.db.execute(
                "UPDATE stages SET status='running', attempts=attempts+1, error=NULL,"
                " error_code=NULL, conversation_id=NULL, updated_at=?"
                " WHERE job_id=? AND stage=?",
                (time.time(), job_id, stage),
            )
        return self.db.execute(
            "SELECT attempts FROM stages WHERE job_id=? AND stage=?", (job_id, stage)
        ).fetchone()[0]

    def record_conversation(self, job_id: str, stage: str, conversation_id: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE stages SET conversation_id=?, updated_at=? WHERE job_id=? AND stage=?",
                (conversation_id, time.time(), job_id, stage),
            )

    def attempt_number(self, job_id: str, stage: str) -> int:
        return self.db.execute(
            "SELECT attempts FROM stages WHERE job_id=? AND stage=?", (job_id, stage)
        ).fetchone()[0]

    def mark_interrupted(self, job_id: str, stage: str) -> None:
        with self.db:
            self._log_attempt(job_id, stage, "interrupted", "coordinator restarted mid-turn")

    def complete(self, job_id: str, stage: str, output: str, evidence: dict) -> str:
        evidence_id = f"{job_id}:{stage}:{self.attempt_number(job_id, stage)}"
        with self.db:
            self.db.execute(
                "UPDATE stages SET status='completed', output=?, evidence_id=?,"
                " updated_at=? WHERE job_id=? AND stage=?",
                (output, evidence_id, time.time(), job_id, stage),
            )
            self._log_attempt(job_id, stage, "completed", json.dumps(evidence))
        return evidence_id

    def block(self, job_id: str, stage: str, code: str, error: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE stages SET status='blocked', error_code=?, error=?, updated_at=?"
                " WHERE job_id=? AND stage=?",
                (code, error, time.time(), job_id, stage),
            )
            self._log_attempt(job_id, stage, "blocked", f"{code}: {error}")

    def _log_attempt(self, job_id: str, stage: str, outcome: str, detail: str) -> None:
        row = self.db.execute(
            "SELECT attempts, conversation_id FROM stages WHERE job_id=? AND stage=?",
            (job_id, stage),
        ).fetchone()
        self.db.execute(
            "INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
            (job_id, stage, row["attempts"], row["conversation_id"], outcome, detail,
             time.time()),
        )

    def attempt_log(self, job_id: str, stage: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM attempts WHERE job_id=? AND stage=? ORDER BY attempt",
            (job_id, stage),
        ).fetchall()
