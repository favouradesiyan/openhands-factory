"""SQLite state: one row per (job, stage) with profile, conversation and evidence."""

from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
import time
import uuid
from threading import local
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    job_id TEXT PRIMARY KEY, project TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'brief', source_ref TEXT, parent TEXT,
    branch TEXT, draft_url TEXT, status TEXT NOT NULL DEFAULT 'pending',
    current_stage TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    finished_at REAL, error_code TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS stage_events (
    job_id TEXT NOT NULL, stage TEXT NOT NULL, attempt INTEGER NOT NULL,
    event TEXT NOT NULL, at REAL NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS redactions (
    length INTEGER NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(length, digest)
);



CREATE TABLE IF NOT EXISTS autofix_scans (
    project TEXT PRIMARY KEY, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS autofix_findings (
    fingerprint TEXT PRIMARY KEY, project TEXT NOT NULL, issue_identity TEXT UNIQUE,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS features (
    feature_id TEXT PRIMARY KEY, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feature_members (
    identity TEXT PRIMARY KEY, feature_id TEXT NOT NULL, task_key TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jira_sources (
    site TEXT NOT NULL, source_id TEXT NOT NULL, feature_id TEXT NOT NULL, task_key TEXT,
    is_root INTEGER NOT NULL, block_code TEXT, block_reason TEXT,
    block_seq INTEGER NOT NULL DEFAULT 0, recovered_at REAL, PRIMARY KEY(site, source_id)
);
CREATE INDEX IF NOT EXISTS jira_source_feature ON jira_sources(feature_id, is_root);
CREATE TABLE IF NOT EXISTS jira_keys (
    site TEXT NOT NULL, issue_key TEXT NOT NULL, source_id TEXT NOT NULL, PRIMARY KEY(site, issue_key)
);
CREATE TABLE IF NOT EXISTS jira_poll_baselines (
    site TEXT PRIMARY KEY, first_run REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jira_receipts (
    site TEXT NOT NULL, root_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'intake',
    token TEXT NOT NULL, status TEXT NOT NULL, outcome TEXT, updated_at REAL NOT NULL,
    PRIMARY KEY(site, root_id, kind)
);
CREATE TABLE IF NOT EXISTS mirror_attempts (
    token TEXT PRIMARY KEY, feature_id TEXT NOT NULL, slot TEXT NOT NULL,
    target TEXT NOT NULL, status TEXT NOT NULL, evidence TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS pending_mirror ON mirror_attempts(feature_id, slot)
    WHERE status='pending';
CREATE TABLE IF NOT EXISTS capacity (
    job_id TEXT PRIMARY KEY, project TEXT NOT NULL, feature_id TEXT
);
CREATE TABLE IF NOT EXISTS leases (
    job_id TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    job_id TEXT PRIMARY KEY, data TEXT NOT NULL
);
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
    input_sha: str | None


class StateStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._guards = local()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._uri = str(path) == ":memory:"
        self._dsn = f"file:{uuid.uuid4().hex}?mode=memory&cache=shared" if self._uri else str(path)
        self.db = sqlite3.connect(self._dsn, uri=self._uri)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(stages)")}
        for name, kind in {"input_sha": "TEXT", "configured_model": "TEXT", "started_at": "REAL", "finished_at": "REAL",
                           "tokens": "TEXT", "cost": "REAL", "log_path": "TEXT"}.items():
            if name not in columns:
                self.db.execute(f"ALTER TABLE stages ADD COLUMN {name} {kind}")
                if name == "configured_model":
                    self.db.execute("UPDATE stages SET configured_model=model")
        self.db.execute(
            "INSERT OR IGNORE INTO runs(job_id,project,created_at,updated_at)"
            " SELECT job_id,project,created_at,created_at FROM jobs"
        )
        self.db.commit()

    def capture_environment(self, *environments):
        from .redaction import fingerprints
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO redactions VALUES (?,?)",
                                fingerprints(environments))

    def begin_run(self, job_id, project, source_kind="brief", source_ref=None, parent=None):
        now = time.time()
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO runs(job_id,project,source_kind,source_ref,parent,"
                "created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                (job_id, project, source_kind, source_ref, parent, now, now),
            )
            self.db.execute(
                "UPDATE runs SET status='running', finished_at=NULL, error=NULL, error_code=NULL,"
                " updated_at=? WHERE job_id=?", (now, job_id),
            )

    def finish_run(self, job_id, status, error_code=None, error=None):
        now = time.time()
        with self.db:
            self.db.execute(
                "UPDATE runs SET status=?,updated_at=?,finished_at=?,error_code=?,error=?"
                " WHERE job_id=? AND (status!=? OR finished_at IS NULL"
                " OR error_code IS NOT ? OR error IS NOT ?)",
                (status, now, now, error_code, error, job_id, status, error_code, error),
            )

    def run_phase(self, job_id, phase):
        with self.db:
            self.db.execute("UPDATE runs SET current_stage=?,updated_at=? WHERE job_id=?",
                            (phase, time.time(), job_id))

    def _stage_event(self, job_id, stage, event):
        row = dict(self.db.execute("SELECT * FROM stages WHERE job_id=? AND stage=?",
                                   (job_id, stage)).fetchone())
        data = {k: row[k] for k in ("role", "profile", "model", "conversation_id", "evidence_id",
                                    "started_at", "finished_at", "tokens", "cost", "error_code", "error")}
        self.db.execute("INSERT INTO stage_events VALUES (?,?,?,?,?,?)",
                        (job_id, stage, row["attempts"], event, time.time(), json.dumps(data)))

    def stage_metadata(self, job_id, stage, metadata):
        with self.db:
            self.db.execute(
                "UPDATE stages SET model=coalesce(?,model),tokens=?,cost=? WHERE job_id=? AND stage=?",
                (metadata.get("model"), json.dumps(metadata.get("tokens")), metadata.get("cost"),
                 job_id, stage),
            )

    def close(self) -> None:
        self.db.close()

    def seed_job(self, job_id: str, project: str, task: str, stages: list[dict], *,
                 source_kind: str = "brief") -> None:
        """Idempotently create a job and its stage rows (existing rows untouched)."""
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO runs(job_id,project,source_kind,created_at,updated_at)"
                " VALUES (?,?,?,?,?)",
                (job_id, project, source_kind, time.time(), time.time()),
            )
            self.db.execute(
                "INSERT OR IGNORE INTO jobs VALUES (?,?,?,?)",
                (job_id, project, task, time.time()),
            )
            for seq, s in enumerate(stages):
                self.db.execute(
                    "INSERT OR IGNORE INTO stages (job_id, stage, seq, role, profile,"
                    " model, configured_model, status, updated_at) VALUES (?,?,?,?,?,?,?, 'pending', ?)",
                    (job_id, s["stage"], seq, s["role"], s["profile"], s.get("model"), s.get("model"),
                     time.time()),
                )

    def job(self, job_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()

    def job_sequence(self, job_id: str) -> int | None:
        row = self.db.execute("SELECT rowid FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return row[0] if row else None

    def completed_hunters(self, project, conversation_id):
        return self.db.execute(
            "SELECT stages.* FROM stages JOIN jobs USING(job_id) WHERE jobs.project=?"
            " AND stages.stage='hunter' AND stages.status='completed' AND stages.conversation_id=?",
            (project, conversation_id),
        ).fetchall()

    def stages(self, job_id: str) -> list[StageRow]:
        rows = self.db.execute(
            "SELECT * FROM stages WHERE job_id=? ORDER BY seq", (job_id,)
        ).fetchall()
        return [StageRow(**{k: r[k] for k in StageRow.__dataclass_fields__}) for r in rows]

    def reassign(self, job_id: str, stage: str, profile: str, model: str | None) -> None:
        """Pick up role changes from config for a stage that has not completed."""
        row = self.db.execute(
            "SELECT profile, model, configured_model, status FROM stages WHERE job_id=? AND stage=?",
            (job_id, stage),
        ).fetchone()
        if row["status"] == "completed" or (row["profile"], row["configured_model"]) == (profile, model):
            return
        with self.db:
            # Keep the old conversation in the attempt log; status must not show it
            # next to the new profile.
            self._log_attempt(
                job_id, stage, "reassigned",
                f"{row['profile']}/{row['model']} -> {profile}/{model}",
            )
            self.db.execute(
                "UPDATE stages SET profile=?, model=?, configured_model=?, conversation_id=NULL"
                " WHERE job_id=? AND stage=?",
                (profile, model, model, job_id, stage),
            )

    def start_attempt(self, job_id: str, stage: str) -> int:
        with self.db:
            self.db.execute(
                "UPDATE stages SET status='running', attempts=attempts+1, error=NULL,"
                " error_code=NULL, conversation_id=NULL, output=NULL, evidence_id=NULL,"
                " model=configured_model, tokens=NULL, cost=NULL, log_path=NULL,"
                " started_at=?, finished_at=NULL, updated_at=?"
                " WHERE job_id=? AND stage=?",
                (time.time(), time.time(), job_id, stage),
            )
            self.db.execute("UPDATE runs SET current_stage=?,updated_at=? WHERE job_id=?",
                            (stage, time.time(), job_id))
            self._stage_event(job_id, stage, "started")
        return self.db.execute(
            "SELECT attempts FROM stages WHERE job_id=? AND stage=?", (job_id, stage)
        ).fetchone()[0]

    def record_conversation(self, job_id: str, stage: str, conversation_id: str) -> None:
        log_path = None
        if self.path != ":memory:":
            try:
                log_path = str(Path(self.path).resolve().parent / "conversations" /
                               uuid.UUID(conversation_id).hex / "events")
            except ValueError:
                pass
        with self.db:
            self.db.execute("UPDATE stages SET log_path=? WHERE job_id=? AND stage=?",
                            (log_path, job_id, stage))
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
                " finished_at=?, updated_at=? WHERE job_id=? AND stage=?",
                (output, evidence_id, time.time(), time.time(), job_id, stage),
            )
            self._log_attempt(job_id, stage, "completed", json.dumps(evidence))
            self._stage_event(job_id, stage, "finished")
        return evidence_id

    def block(self, job_id: str, stage: str, code: str, error: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE stages SET status='blocked', error_code=?, error=?, finished_at=?, updated_at=?"
                " WHERE job_id=? AND stage=?",
                (code, error, time.time(), time.time(), job_id, stage),
            )
            self._log_attempt(job_id, stage, "blocked", f"{code}: {error}")
            self._stage_event(job_id, stage, "blocked")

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

    def delivery(self, job_id: str) -> dict | None:
        row = self.db.execute("SELECT data FROM deliveries WHERE job_id=?", (job_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_delivery(self, job_id: str, data: dict, *, restart_owner=None, owner=None) -> None:
        now = time.time()
        data.setdefault("created_at", now)
        data["updated_at"] = now
        with self.db:
            if data.get("issue_identity") or owner is not None or restart_owner is not None:
                self.db.execute("BEGIN IMMEDIATE")
            if issue_identity := data.get("issue_identity"):
                from .errors import StageBlocked
                finding = self.finding_for_issue(issue_identity)
                fingerprint = finding["fingerprint"] if finding else None
                if fingerprint != data.get("autofix_fingerprint"):
                    raise StageBlocked("finding association changed during issue intake", "FindingConflict")
            if owner is not None:
                self._check_owner((job_id, owner))
            if restart_owner is not None:
                self._check_owner((job_id, restart_owner))
                self.db.execute("UPDATE jobs SET task=? WHERE job_id=?", (data["task"], job_id))
                self.db.execute(
                    "UPDATE stages SET status='pending', model=configured_model, conversation_id=NULL,"
                    " evidence_id=NULL, output=NULL, input_sha=NULL, error=NULL, error_code=NULL,"
                    " started_at=NULL, finished_at=NULL, tokens=NULL, cost=NULL, log_path=NULL, updated_at=?"
                    " WHERE job_id=?", (now, job_id),
                )
            self.db.execute(
                "UPDATE runs SET source_kind='issue',source_ref=?,branch=?,draft_url=?,"
                "updated_at=? WHERE job_id=?",
                (data.get("issue"), data.get("branch"), data.get("draft_url"), now, job_id),
            )
            self.db.execute(
                "INSERT INTO deliveries VALUES (?,?) ON CONFLICT(job_id) DO UPDATE SET data=excluded.data",
                (job_id, json.dumps(data)),
            )

    def start_repair(self, job_id, data, owner):
        """Consume a receipt/budget and invalidate old role inputs in one owned transaction."""
        from .errors import StageBlocked
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._check_owner((job_id, owner))
            saved = self.delivery(job_id)
            key = data["repair"]["receipt"]
            if (saved.get("feedback_pending") != key or saved.get("repair")
                    or len(data["repairs"]) != len(saved.get("repairs", [])) + 1):
                raise StageBlocked("feedback receipt was already consumed", "FeedbackConflict")
            rows = {r.stage: r for r in self.stages(job_id)}
            review = rows["diff_reviewer"]
            from .delivery import approved
            if (review.evidence_id != data["repair"]["prior_review_evidence"]
                    or review.input_sha != data["repair"]["from_sha"]
                    or review.status != "completed" or not approved(review.output or "")):
                raise StageBlocked("repair prior approval changed", "FeedbackConflict")
            data["repair"]["prior_review_approval"] = review.output
            data["repairs"][-1]["prior_review_approval"] = review.output
            self.db.execute(
                "UPDATE stages SET status='pending', conversation_id=NULL, evidence_id=NULL,"
                " output=NULL, input_sha=NULL, error=NULL, error_code=NULL, updated_at=?"
                " WHERE job_id=? AND stage IN ('implementer','diff_reviewer')", (time.time(), job_id),
            )
            self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))

    def bind_input(self, job_id: str, stage: str, sha: str) -> None:
        """Write the immutable review input before invoking the reviewer."""
        with self.db:
            self.db.execute(
                "UPDATE stages SET input_sha=? WHERE job_id=? AND stage=? AND input_sha IS NULL"
                " AND status!='completed'",
                (sha, job_id, stage),
            )
        row = next(r for r in self.stages(job_id) if r.stage == stage)
        if row.input_sha != sha:
            from .errors import StageBlocked
            raise StageBlocked(f"{stage}: HEAD differs from saved input SHA", "HeadMismatch")

    @contextmanager
    def _lease_connection(self):
        db = sqlite3.connect(self._dsn, uri=self._uri, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def claim(self, job_id: str, owner: str, seconds: float, *, project=None,
              global_limit=None, project_limit=None, feature_id=None, feature_limit=None) -> bool:
        with self._lease_connection() as db:
            # Serialize reservations across ordinary delivery and every feature pool.
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            if project is not None:
                active = db.execute(
                    "SELECT c.project, c.feature_id FROM capacity c JOIN leases l USING(job_id)"
                    " WHERE l.expires>?", (now,),
                ).fetchall()
                if (len(active) >= global_limit
                        or sum(r[0] == project for r in active) >= project_limit
                        or (feature_id is not None and
                            sum(r[1] == feature_id for r in active) >= feature_limit)):
                    return False
            result = db.execute(
                "INSERT INTO leases VALUES (?,?,?) ON CONFLICT(job_id) DO UPDATE"
                " SET owner=excluded.owner, expires=excluded.expires WHERE leases.expires<=?",
                (job_id, owner, now + seconds, now),
            )
            if result.rowcount == 1 and project is not None:
                db.execute("INSERT OR REPLACE INTO capacity VALUES (?,?,?)",
                           (job_id, project, feature_id))
            return result.rowcount == 1

    def autofix_scan(self, project):
        row = self.db.execute("SELECT data FROM autofix_scans WHERE project=?", (project,)).fetchone()
        return json.loads(row[0]) if row else None

    def finding(self, fingerprint):
        row = self.db.execute("SELECT data FROM autofix_findings WHERE fingerprint=?",
                              (fingerprint,)).fetchone()
        return json.loads(row[0]) if row else None

    def findings(self, project):
        return [json.loads(r[0]) for r in self.db.execute(
            "SELECT data FROM autofix_findings WHERE project=? ORDER BY rowid", (project,))]

    def finding_by_signal(self, project, fingerprint):
        return self.finding(fingerprint) or next((finding for finding in self.findings(project)
            if fingerprint in finding.get("signals", [])), None)

    def finding_for_issue(self, identity):
        row = self.db.execute("SELECT data FROM autofix_findings WHERE issue_identity=?",
                              (identity,)).fetchone()
        return json.loads(row[0]) if row else None

    def _check_owner(self, reservation):
        from .errors import StageBlocked
        if not self.db.execute("SELECT 1 FROM leases WHERE job_id=? AND owner=? AND expires>?",
                               (*reservation, time.time())).fetchone():
            raise StageBlocked("task lease ownership lost", "LeaseLost")

    def save_scan(self, project, data, reservation):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._check_owner(reservation)
            self.db.execute("INSERT INTO autofix_scans VALUES (?,?) ON CONFLICT(project)"
                            " DO UPDATE SET data=excluded.data", (project, json.dumps(data)))

    def save_finding(self, data, reservation, *, observation=False, scan=None):
        from .errors import StageBlocked
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._check_owner(reservation)
            saved = (self.finding_by_signal(data["project"], data["fingerprint"])
                     if observation else self.finding(data["fingerprint"]))
            if saved and observation:
                # Replayed signals cannot reset verification, approval or delivery.
                signal = data.get("signal", data["fingerprint"])
                data = saved
                if signal != data["fingerprint"] and signal not in data.setdefault("signals", []):
                    data["signals"].append(signal)
                data["observations"] += 1
                data["last_seen"] = time.time()
            elif saved:
                # Actual output can change across verification attempts.
                candidate = {**saved["candidate"], "actual": data["candidate"]["actual"]}
                if (saved["status"] in ("pending", "rejected") and not saved.get("issue_identity")
                        and not saved.get("promotion_intent")):
                    candidate["paths"] = data["candidate"]["paths"]
                elif (saved.get("issue_identity") and data["candidate"]["paths"] != candidate["paths"]):
                    from .autofix import AutofixFactory, allowed_path
                    replays = data.get("evidence", {}).get("replays", {})
                    claim = data.get("hunter_claim", {})
                    scripts = AutofixFactory._replay_scripts(
                        data["candidate"], claim.get("candidate", data["candidate"]),
                        data.get("verification", {}).get("reproducer"),
                    )
                    paths = data["candidate"]["paths"]
                    verified = {r.get("observed_path") for r in replays.values()}
                    retained = {p for p in saved["candidate"]["paths"] if p in data["inputs"]}
                    if (data["status"] != "verified" or data["allowed_paths"] != saved["allowed_paths"]
                            or not set(paths) <= verified | retained
                            or any(not allowed_path(p, saved["allowed_paths"]) for p in paths)
                            or not all(AutofixFactory._valid_replay(replays.get(role, {}), role, script, data)
                                       for role, script in scripts.items())):
                        raise StageBlocked("linked path refresh lacks verified scope", "FindingConflict")
                    candidate["paths"] = paths
                if (any(saved[k] != data[k] for k in ("project", "repo", "base"))
                        or candidate != data["candidate"]):
                    raise StageBlocked("finding identity changed", "FindingConflict")
            if (data.get("issue_identity") and not (saved and saved.get("issue_identity"))
                    and self.delivery(data["delivery_job"])):
                raise StageBlocked("issue already entered delivery before finding association", "FindingConflict")
            try:
                self.db.execute(
                    "INSERT INTO autofix_findings VALUES (?,?,?,?) ON CONFLICT(fingerprint)"
                    " DO UPDATE SET issue_identity=excluded.issue_identity,data=excluded.data",
                    (data["fingerprint"], data["project"], data.get("issue_identity"), json.dumps(data)))
            except sqlite3.IntegrityError:
                raise StageBlocked("issue already belongs to another finding", "FindingConflict") from None
            if scan is not None:
                self.db.execute("INSERT INTO autofix_scans VALUES (?,?) ON CONFLICT(project)"
                                " DO UPDATE SET data=excluded.data", (data["project"], json.dumps(scan)))
        return data

    @contextmanager
    def _write_guard(self, kind, key):
        held = self._guards.__dict__.setdefault("held", set())
        guard = (kind, key)
        if guard in held or self._uri:
            yield
            return
        path = Path(self.path).resolve()
        directory = path.parent / "locks"
        directory.mkdir(exist_ok=True)
        digest = hashlib.sha256(json.dumps([path.name, kind, key]).encode()).hexdigest()
        with (directory / f"{digest}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            held.add(guard)
            try:
                yield
            finally:
                held.remove(guard)

    def feature_guard(self, feature_id):
        return self._write_guard("feature", feature_id)

    def jira_receipt_guard(self, feature_id):
        return self._write_guard("jira-receipt", feature_id)

    def identity_guard(self, identity):
        return self._write_guard("identity", identity)

    @contextmanager
    def write_guards(self, features=(), identities=()):
        with ExitStack() as stack:
            for feature_id in sorted(set(features)):
                stack.enter_context(self.feature_guard(feature_id))
            for identity in sorted(set(identities)):
                stack.enter_context(self.identity_guard(identity))
            yield

    def _project_feature(self, row):
        data = json.loads(row[0])
        if row[1]:
            data.update(status="blocked", error_code=row[1], error=row[2])
            return data
        attempt = self.db.execute(
            "SELECT token, slot, target FROM mirror_attempts WHERE feature_id=? AND status='pending'"
            " ORDER BY slot LIMIT 1", (data["feature_id"],),
        ).fetchone()
        if attempt:
            data["mirror_attempt"] = dict(attempt)
        return data

    _FEATURE_QUERY = (
        "SELECT f.data, s.block_code, s.block_reason FROM features f"
        " LEFT JOIN jira_sources s ON f.feature_id=s.feature_id AND s.is_root=1"
    )

    def feature(self, feature_id):
        row = self.db.execute(self._FEATURE_QUERY + " WHERE f.feature_id=?", (feature_id,)).fetchone()
        return self._project_feature(row) if row else None

    def features(self):
        return [self._project_feature(row) for row in self.db.execute(self._FEATURE_QUERY)]

    def save_feature(self, feature_id, data, *, lease=None, mirror=None):
        identities = [t["identity"] for t in data.get("tasks", {}).values() if t.get("identity")]
        with self.write_guards([feature_id], identities), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if lease and not self.db.execute(
                "SELECT 1 FROM leases WHERE job_id=? AND owner=? AND expires>?",
                (lease.job_id, lease.owner, time.time()),
            ).fetchone():
                from .errors import StageBlocked
                raise StageBlocked("task lease ownership lost", "LeaseLost")
            self._save_feature(feature_id, data)
            if mirror:
                self.finish_mirror(*mirror)

    def _save_feature(self, feature_id, data):
        from .errors import StageBlocked
        from .feature import FeatureSpec
        row = self.db.execute("SELECT data FROM features WHERE feature_id=?", (feature_id,)).fetchone()
        if row and FeatureSpec.model_validate(json.loads(row[0])["spec"]) != FeatureSpec.model_validate(data["spec"]):
            raise StageBlocked("feature id already has a different immutable spec", "FeatureConflict")
        for key, task in data.get("tasks", {}).items():
            identity = task.get("identity")
            if not identity:
                continue
            member = self.feature_member(identity)
            if member and member != (feature_id, key):
                if not (member[0] == feature_id and data["status"] == "blocked"):
                    raise StageBlocked(f"{identity} already belongs to another feature task", "FeatureConflict")
            self.db.execute("INSERT OR IGNORE INTO feature_members VALUES (?,?,?)",
                            (identity, feature_id, key))
        payload = {k: v for k, v in data.items() if k != "mirror_attempt"}
        if row:
            block = self.db.execute("SELECT block_code, block_reason FROM jira_sources"
                                    " WHERE feature_id=? AND is_root=1", (feature_id,)).fetchone()
            if block and block[0] and (payload.get("error_code"), payload.get("error")) == tuple(block):
                # A projected source block belongs only on its source row.
                original = json.loads(row[0])
                for key in ("status", "error_code", "error"):
                    if key in original:
                        payload[key] = original[key]
                    else:
                        payload.pop(key, None)
        self.db.execute(
            "INSERT INTO features VALUES (?,?) ON CONFLICT(feature_id) DO UPDATE SET data=excluded.data",
            (feature_id, json.dumps(payload)),
        )

    def jira_source(self, site, source_id):
        return self.db.execute(
            "SELECT * FROM jira_sources WHERE site=? AND source_id=?", (site, source_id),
        ).fetchone()

    def block_jira(self, feature_ids, code, reason):
        with self.write_guards(feature_ids), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.executemany(
                "UPDATE jira_sources SET block_code=?, block_reason=?, block_seq=block_seq+1"
                " WHERE feature_id=? AND is_root=1"
                " AND (block_code IS NULL OR block_code='HierarchyIncomplete')",
                [(code, reason, fid) for fid in feature_ids],
            )

    def jira_receipt(self, site, root_id):
        return self.db.execute(
            "SELECT * FROM jira_receipts WHERE site=? AND root_id=? AND kind='intake'",
            (site, root_id),
        ).fetchone()

    def claim_jira_receipt(self, site, root_id):
        token = uuid.uuid4().hex
        with self.db:
            result = self.db.execute(
                "INSERT OR IGNORE INTO jira_receipts(site,root_id,token,status,updated_at)"
                " VALUES (?,?,?,'sending',?)", (site, root_id, token, time.time()),
            )
        return token if result.rowcount else None

    def finish_jira_receipt(self, site, root_id, token, status, outcome=None):
        with self.db:
            self.db.execute(
                "UPDATE jira_receipts SET status=?, outcome=?, updated_at=?"
                " WHERE site=? AND root_id=? AND kind='intake' AND token=?"
                " AND status IN ('sending','uncertain')",
                (status, outcome, time.time(), site, root_id, token),
            )

    def pending_mirror(self, feature_id, slot):
        return self.db.execute(
            "SELECT * FROM mirror_attempts WHERE feature_id=? AND slot=? AND status='pending'",
            (feature_id, slot),
        ).fetchone()

    def start_mirror(self, feature_id, slot, target):
        token = uuid.uuid4().hex
        with self.db:
            self.db.execute("INSERT INTO mirror_attempts VALUES (?,?,?,?,'pending',NULL)",
                            (token, feature_id, slot, target))
        return token

    def finish_mirror(self, token, status, evidence=None):
        self.db.execute(
            "UPDATE mirror_attempts SET status=?, evidence=? WHERE token=? AND status='pending'",
            (status, evidence, token),
        )

    def feature_member(self, identity):
        row = self.db.execute("SELECT feature_id, task_key FROM feature_members WHERE identity=?",
                              (identity,)).fetchone()
        return tuple(row) if row else None

    def has_legacy_gitlab_members(self):
        return self.db.execute(
            "SELECT 1 FROM feature_members WHERE identity LIKE 'gitlab:%'"
            " AND identity NOT LIKE 'gitlab:https://%' LIMIT 1"
        ).fetchone() is not None

    def renew(self, job_id: str, owner: str, seconds: float) -> bool:
        with self._lease_connection() as db:
            return db.execute(
                "UPDATE leases SET expires=? WHERE job_id=? AND owner=? AND expires>?",
                (time.time() + seconds, job_id, owner, time.time()),
            ).rowcount == 1

    def owns(self, job_id: str, owner: str) -> bool:
        with self._lease_connection() as db:
            return db.execute(
                "SELECT 1 FROM leases WHERE job_id=? AND owner=? AND expires>?",
                (job_id, owner, time.time()),
            ).fetchone() is not None

    def release(self, job_id: str, owner: str) -> None:
        with self._lease_connection() as db:
            db.execute("DELETE FROM leases WHERE job_id=? AND owner=?", (job_id, owner))
