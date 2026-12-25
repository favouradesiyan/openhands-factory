"""SQLite state: one row per (job, stage) with profile, conversation and evidence."""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import sqlite3
import time
import uuid
from copy import deepcopy
from threading import Lock, local
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigError, StageBlocked, StateReconciliationError
from .manual import ManualLease, drain
from .fallback import PROVIDER_REASONS, timing

MAX_WAIT_INTERVAL = 30


def governing_lease(target):
    """Map delivery children and scan stages to their coordinator's lease."""
    if isinstance(target, tuple):
        return f"feature:{target[1]}:scheduler"
    scan = re.fullmatch(r"autofix:(.*):[0-9a-f]{32}:(?:hunter|[0-9a-f]{64}:verifier(?::hunter)?)",
                        target, flags=re.DOTALL)
    if scan:
        return f"autofix:{scan[1]}:scan"
    if target.startswith("autofix:") and target.endswith(":scan"):
        return target
    return _feedback_parent(target) or target


def _feedback_parent(job_id):
    match = re.fullmatch(r"(.*:issue-[0-9]+):feedback:[0-9a-f]{64}", job_id, flags=re.DOTALL)
    return match[1] if match else None


INSPECTIONS = ("source-check", "delivery-gate")  # Marked Git that only reads the checkout.


def same_delivery(saved, expected):
    """Compare persisted JSON types too: Python equality accepts 1 in place of True. Only the save time may differ."""
    saved, expected = (json.dumps({k: v for k, v in record.items() if k != "updated_at"}, sort_keys=True)
                       for record in (saved, expected))
    return saved == expected


def _reservation(lease):
    if lease is None:
        from .errors import StageBlocked
        raise StageBlocked("task lease ownership required", "LeaseLost")
    return (lease.job_id, lease.owner) if hasattr(lease, "owner") else lease


SCHEMA = """
CREATE TABLE IF NOT EXISTS manual_database (singleton INTEGER PRIMARY KEY CHECK(singleton=1), id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS manual_jobs (job_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stage_baselines (
    job_id TEXT NOT NULL, stage TEXT NOT NULL, sha TEXT NOT NULL,
    models TEXT NOT NULL DEFAULT '[]', captured_attempt INTEGER, PRIMARY KEY(job_id,stage)
);
CREATE TABLE IF NOT EXISTS profile_circuits (
    profile TEXT PRIMARY KEY, unavailable_until REAL NOT NULL, reason TEXT NOT NULL
);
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
CREATE TABLE IF NOT EXISTS prompt_redactions (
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
    configured_profile: str | None
    configured_model: str | None
    models: str | None
    fallback_reason: str | None
    identity_version: int
    model_identity_source: str | None


class StateStore:
    def __init__(self, path: str | Path):
        self.path = str(path) if str(path) == ":memory:" else str(Path(path).resolve())
        if self.path == ":memory:":
            self.manual_lock = Lock()
        self._guards = local()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._uri = str(path) == ":memory:"
        self._dsn = f"file:{uuid.uuid4().hex}?mode=memory&cache=shared" if self._uri else str(path)
        self.db = sqlite3.connect(self._dsn, uri=self._uri)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(stages)")}
        for name, kind in {"input_sha": "TEXT", "configured_model": "TEXT",
                           "configured_profile": "TEXT", "models": "TEXT", "fallback_reason": "TEXT",
                           "tokens": "TEXT", "cost": "REAL", "started_at": "REAL", "finished_at": "REAL",
                           "log_path": "TEXT", "identity_version": "INTEGER NOT NULL DEFAULT 0",
                           "model_identity_source": "TEXT",
                           "legacy_requested_model": "INTEGER NOT NULL DEFAULT " +
                               ("1" if "configured_model" not in columns else "0")}.items():
            if name not in columns:
                self.db.execute(f"ALTER TABLE stages ADD COLUMN {name} {kind}")
        if "models" not in {r[1] for r in self.db.execute("PRAGMA table_info(stage_baselines)")}:
            self.db.execute("ALTER TABLE stage_baselines ADD COLUMN models TEXT NOT NULL DEFAULT '[]'")
        if "captured_attempt" not in {r[1] for r in self.db.execute("PRAGMA table_info(stage_baselines)")}:
            self.db.execute("ALTER TABLE stage_baselines ADD COLUMN captured_attempt INTEGER")
        if not self.db.execute("SELECT 1 FROM manual_database").fetchone():
            self.db.execute("INSERT OR IGNORE INTO manual_database VALUES (1,?)", (str(uuid.uuid4()),))
        self.db.commit()

    @staticmethod
    def _safe_circuit(row):
        # Older databases stored the provider message. Leave that evidence in place.
        circuit = dict(row)
        if circuit["reason"] not in PROVIDER_REASONS:
            circuit["reason"] = "provider unavailable"
        return circuit

    def circuit(self, profile):
        row = self.db.execute("SELECT * FROM profile_circuits WHERE profile=? AND unavailable_until>?",
                              (profile, time.time())).fetchone()
        return self._safe_circuit(row) if row else None

    def circuits(self):
        return [self._safe_circuit(r) for r in self.db.execute(
            "SELECT * FROM profile_circuits WHERE unavailable_until>?", (time.time(),))]

    def _upsert_circuit(self, profile, code, until):
        if code not in PROVIDER_REASONS:
            raise ValueError("invalid circuit classification")
        return self.db.execute(
            "INSERT INTO profile_circuits VALUES (?,?,?) ON CONFLICT(profile) DO UPDATE SET"
            " unavailable_until=max(unavailable_until,excluded.unavailable_until), reason=excluded.reason"
            " RETURNING unavailable_until", (profile, until, code)).fetchone()[0]

    def trip_circuit(self, job_id, stage, profile, code, until, *, lease=None, dispatch=None):
        """Record availability without authorizing handoff of an uncertain writer."""
        with self.db:
            self._owned(lease, job_id, dispatch=dispatch)
            expiry = self._upsert_circuit(profile, code, until)
            self._log_attempt(job_id, stage, "circuit", f"{profile}: {code} until {expiry}")
            self._stage_event(job_id, stage, "circuit")

    def fallback(self, job_id, stage, profile, reason, until=None, *, code=None, lease=None, dispatch=None, clean_retry=None):
        """Atomically persist a provider failure and its circuit before selecting another."""
        with self.db:
            self._owned(lease, job_id, dispatch=dispatch)
            if until is not None:
                self._upsert_circuit(profile, code if code is not None else reason, until)
            self.db.execute("UPDATE stages SET fallback_reason=? WHERE job_id=? AND stage=?",
                            (reason, job_id, stage))
            self._log_attempt(job_id, stage, "fallback", f"{profile}: {reason}")
            self._checkpoint_clean_retry(job_id, stage, lease, clean_retry)
            self._stage_event(job_id, stage, "fallback")

    def stage_metadata(self, job_id, stage, metadata, *, lease=None, dispatch=None):
        with self.db:
            self._owned(lease, job_id, dispatch=dispatch)
            self._manual_attempt(lease, job_id, stage)
            row = self.db.execute("SELECT models FROM stages WHERE job_id=? AND stage=?",
                                  (job_id, stage)).fetchone()
            models = json.loads(row[0] or "[]")
            if metadata.get("contributed", True):
                for model in metadata.get("models", [metadata.get("model")]):
                    model = model if isinstance(model, str) and model.strip() else None
                    if model not in models:
                        models.append(model)
            # A proven no-turn failure is settled with the state restart uses to interpret it.
            settle = "pending" if metadata.get("contributed", True) is False and not isinstance(lease, ManualLease) else None
            self.db.execute(
                "UPDATE stages SET profile=coalesce(?,profile), model=?, models=?, tokens=?, cost=?,"
                " model_identity_source=?,"
                " status=CASE WHEN status='running' THEN coalesce(?,status) ELSE status END"
                " WHERE job_id=? AND stage=?",
                (metadata.get("profile"), metadata.get("model"), json.dumps(models), json.dumps(metadata.get("tokens")),
                 metadata.get("cost"), metadata.get("model_identity_source"), settle, job_id, stage))

    def reconcile_model_identity(self, job_id, *, lease=None):
        """Reconcile only owned retained history; opening a database changes schema only."""
        from .errors import StageBlocked, StateReconciliationError
        try:
            return self._reconcile_model_identity(job_id, lease=lease)
        except StageBlocked:
            raise
        except Exception as exc:
            raise StateReconciliationError(f"Identity reconciliation did not complete: {exc}") from exc

    def _reconcile_model_identity(self, job_id, *, lease=None, preview=None):
        with self.db:
            self._owned(lease, job_id, unowned_code="LeaseLost")
            if preview is None:
                self.db.execute(
                    "INSERT OR IGNORE INTO runs(job_id,project,created_at,updated_at)"
                    " SELECT job_id,project,created_at,created_at FROM jobs WHERE job_id=?", (job_id,))
            for row in self.db.execute("SELECT * FROM stages WHERE job_id=? AND identity_version=0",
                                       (job_id,)).fetchall():
                proven = {}
                for record in self.attempt_log(job_id, row["stage"]):
                    if record["outcome"] != "completed":
                        continue
                    try:
                        data = json.loads(record["detail"])
                        usage = data["usage"]
                        executor = data["executor"]
                        raw = usage.get("model_identity_source") == "acp_config_option_response"
                        if executor.startswith("api:") or (executor.startswith("acp:") and raw):
                            ids = usage.get("models", [usage.get("model")])
                            if ids and all(isinstance(model, str) and model.strip() for model in ids):
                                proven[record["attempt"]] = ids
                    except (TypeError, ValueError, KeyError, AttributeError):
                        continue
                # Parent receipts distinguish failures before inference from
                # retained work. An empty ledger is explicit evidence, not NULL.
                for event in self.db.execute(
                    "SELECT attempt,data FROM stage_events WHERE job_id=? AND stage=? AND event='blocked'",
                    (job_id, row["stage"]),
                ):
                    try:
                        data = json.loads(event["data"])
                        models = json.loads(data["models"])
                        if ((data["error_code"] == "ApiAuthRequired" and data.get("model") is None
                             and isinstance(models, list))
                                or (data["error_code"] in {"ACPAuthRequired", "ModelMismatch", "ModelConflict"}
                                    and models == [])):
                            proven.setdefault(event["attempt"], [])
                    except (TypeError, ValueError, KeyError):
                        continue
                def reconcile(models, through):
                    discarded = self._discarded_review_attempt(job_id, row, through)
                    ids = json.loads(models or ("[null]" if through else "[]"))
                    ids = list(dict.fromkeys(m if isinstance(m, str) and m.strip() else None for m in ids))
                    if discarded and through == discarded and models is None:
                        ids = []
                    verified = (through is not None
                                and all(n in proven for n in range(discarded + 1, through + 1))
                                and set(ids).issubset({m for n, values in proven.items()
                                                       if discarded < n <= through for m in values}))
                    if not verified and None not in ids:
                        ids.append(None)
                    return json.dumps(ids)

                through = row["attempts"] or (None if row["status"] in ("running", "completed") else 0)
                models = reconcile(row["models"], through)
                if preview is not None:
                    preview[row["stage"]] = json.loads(models)
                    continue
                self.db.execute(
                    "UPDATE stages SET models=?, identity_version=1,"
                    " configured_profile=coalesce(configured_profile,profile),"
                    " configured_model=CASE WHEN legacy_requested_model=1 THEN coalesce(configured_model,model)"
                    " ELSE configured_model END, legacy_requested_model=0,"
                    " model=CASE WHEN models IS NULL THEN NULL ELSE model END WHERE job_id=? AND stage=?",
                    (models, job_id, row["stage"]))
                for baseline in self.db.execute(
                    "SELECT models,captured_attempt FROM stage_baselines WHERE job_id=? AND stage=?",
                    (job_id, row["stage"]),
                ).fetchall():
                    self.db.execute("UPDATE stage_baselines SET models=? WHERE job_id=? AND stage=?",
                                    (reconcile(baseline["models"], baseline["captured_attempt"]),
                                     job_id, row["stage"]))

    def _discarded_review_attempt(self, job_id, row, through):
        """Recognize the old runner's explicit review-discard receipt, never author work."""
        if through is None or row["stage"] != "diff_reviewer" or row["role"] != "diff_reviewer":
            return 0
        try:
            data = self.delivery(job_id) or {}
            discarded = 0
            for repair in [*data.get("repairs", []), data.get("repair", {})]:
                if not isinstance(repair, dict) or "prior_review_evidence" not in repair:
                    continue
                receipt = data["feedback_receipts"][repair["receipt"]]
                job, stage, attempt = repair["prior_review_evidence"].rsplit(":", 2)
                if (job == job_id and stage == row["stage"] and receipt["status"] in ("confirmed", "repaired")
                        and 0 < int(attempt) <= min(through, row["attempts"])):
                    discarded = max(discarded, int(attempt))
            if discarded == row["attempts"] and row["models"] is None:
                repair = data["repair"]
                if (row["status"] != "pending" or row["model"] is not None
                        or row["conversation_id"] is not None or row["evidence_id"] is not None
                        or row["output"] is not None or data["repairs"][-1]["receipt"] != repair["receipt"]
                        or (row["input_sha"] is not None and (data["checks"]["status"] != "passed"
                                                            or data["checks"]["sha"] != row["input_sha"]))):
                    return 0
            return discarded
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            return 0

    def contributing_models(self, job_id, stage):
        row = next(r for r in self.stages(job_id) if r.stage == stage)
        # Historical requested IDs cannot establish model identity.
        return [m if isinstance(m, str) and m.strip() else None for m in json.loads(row.models or "[null]")]

    def log_attempt(self, job_id, stage, outcome, detail, *, lease=None, dispatch=None, clean_retry=None):
        with self.db:
            self._owned(lease, job_id, dispatch=dispatch)
            self._log_attempt(job_id, stage, outcome, detail)
            if outcome == "retry":
                self._checkpoint_clean_retry(job_id, stage, lease, clean_retry)
                self._stage_event(job_id, stage, "retry")

    def _checkpoint_clean_retry(self, job_id, stage, lease, clean_retry):
        if clean_retry is not None and lease and _reservation(lease)[0] == job_id:
            # Only this dispatch's owner can attest to every attempt since it began.
            after, attempt = clean_retry
            data = self.delivery(job_id)
            policy = data["initial_repair"]
            if (policy.get("dispatch") == {"stage": stage, "after_attempt": after}
                    and self.db.execute("SELECT 1 FROM stages WHERE job_id=? AND stage=?"
                                        " AND attempts=? AND status='pending'",
                                        (job_id, stage, attempt)).fetchone()):
                policy["clean_retry"] = {"proof_version": 1, "stage": stage, "attempt": attempt}
                self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))

    def capture_environment(self, *environments, credential_vars=()):
        from .redaction import fingerprints, is_secret_key
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO redactions VALUES (?,?)",
                                fingerprints(environments))
            # Agent feedback must preserve ordinary settings that happen to match evidence.
            self.db.executemany("INSERT OR IGNORE INTO prompt_redactions VALUES (?,?)",
                                fingerprints([{f"credential:{k}" if k in credential_vars else k: v
                                               for k, v in env.items()
                                               if k in credential_vars or is_secret_key(k)}
                                              for env in environments]))

    def begin_run(self, job_id, project, source_kind="brief", source_ref=None, parent=None, *, lease=None):
        now = time.time()
        with self.db:
            self._owned(lease, job_id)
            self.db.execute(
                "INSERT OR IGNORE INTO runs(job_id,project,source_kind,source_ref,parent,"
                "created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                (job_id, project, source_kind, source_ref, parent, now, now),
            )
            self.db.execute(
                "UPDATE runs SET status='running', finished_at=NULL, error=NULL, error_code=NULL,"
                " updated_at=? WHERE job_id=?", (now, job_id),
            )

    def finish_run(self, job_id, status, error_code=None, error=None, *, lease=None):
        """Settle a run; ``lease`` is the owning task's (job_id, owner), checked in the same transaction."""
        with self.db:
            self._owned(lease, job_id)
            if isinstance(lease, ManualLease) and status == "completed":
                rows = self.stages(job_id)
                if lease.record["operation"] or lease.record["receipt"] or not rows or any(
                        r.status != "completed" for r in rows):
                    raise StateReconciliationError("manual job has unsettled stages")
            self._finish_run(job_id, status, error_code, error)

    def _owned(self, lease, target, *, begin="IMMEDIATE", unowned_code="LeaseActive", dispatch=None):
        """Begin an owned transaction; with ``dispatch``, only while that captured dispatch is still saved."""
        self.db.execute(f"BEGIN {begin}")
        self._check_target_owner(lease, target, unowned_code=unowned_code)
        if isinstance(lease, ManualLease):
            if lease.lost.is_set() or not self.is_manual(target) or self.manual(target) != lease.record:
                raise StageBlocked("manual ownership changed", "LeaseLost")
        if dispatch is not None:
            saved = ((self.delivery(target) or {}).get("initial_repair") or {}).get("dispatch")
            if json.dumps(saved, sort_keys=True) != json.dumps(dispatch, sort_keys=True):
                raise StateReconciliationError("saved dispatch changed during its invocation; the newer record was kept")

    def _check_target_owner(self, lease, target, *, unowned_code="LeaseActive"):
        from .errors import StageBlocked
        key = governing_lease(target)
        if lease is not None:
            reservation = _reservation(lease)
            if reservation[0] != key:
                raise StageBlocked("reservation does not govern this record", "LeaseLost")
            self._check_owner(reservation)
        elif self.db.execute("SELECT 1 FROM leases WHERE job_id=? AND expires>?",
                             (key, time.time())).fetchone():
            raise StageBlocked("record has a live lease; task lease ownership required", unowned_code)

    def _finish_run(self, job_id, status, error_code, error):
        now = time.time()
        self.db.execute(
            "UPDATE runs SET status=?,updated_at=?,finished_at=?,error_code=?,error=?"
            " WHERE job_id=? AND (status!=? OR finished_at IS NULL"
            " OR error_code IS NOT ? OR error IS NOT ?)",
            (status, now, now, error_code, error, job_id, status, error_code, error),
        )

    def _can_settle_baseline_dispatch(self, job_id, data, stage, after_attempt, *, expected_status):
        """The caller establishes ownership and baseline provenance in this transaction."""
        policy = (data or {}).get("initial_repair")
        if (not isinstance(policy, dict) or policy.get("version") != 2
                or data.get("draft_url") or data.get("repair")
                or stage not in ("planner", "plan_reviewer", "implementer", "diff_reviewer")
                or type(after_attempt) is not int or after_attempt < 0
                or policy.get("dispatch") != {"stage": stage, "after_attempt": after_attempt}
                or type(policy["dispatch"]["after_attempt"]) is not int
                or not isinstance(policy.get("receipts"), list) or not isinstance(data.get("repairs", []), list)):
            return False
        rows = {r.stage: r for r in self.stages(job_id)}
        row = rows.get(stage)
        proof = policy.get("clean_retry")
        if (not row or row.status != expected_status or row.attempts <= after_attempt
                or row.output is not None or row.evidence_id is not None
                or proof != {"proof_version": 1, "stage": stage, "attempt": row.attempts}
                or type(proof["proof_version"]) is not int or type(proof["attempt"]) is not int
                or any(not item.get("git") for item in self.interrupted_items(job_id, data))):
            return False
        if "commit_intent" in policy:
            intent, author = policy["commit_intent"], rows.get("implementer")
            if (stage != "diff_reviewer" or not isinstance(intent, dict)
                    or not author or author.status != "completed" or not author.evidence_id
                    or intent.get("evidence") != author.evidence_id
                    or not isinstance(intent.get("parent"), str) or not intent["parent"]
                    or not isinstance(policy.get("owned_head"), str) or not policy["owned_head"]
                    or policy["owned_head"] == intent["parent"]):
                return False
        recorded = False
        for entry in self.attempt_log(job_id, stage):
            latest = entry["attempt"] == row.attempts
            if entry["outcome"] not in ("retry", "fallback"):
                continue
            if entry["outcome"] == "retry":
                # Resubmission parses all retries before filtering by profile and epoch.
                try:
                    retry = json.loads(entry["detail"])
                except (TypeError, ValueError, RecursionError):
                    return False
                if (not isinstance(retry, dict) or not isinstance(retry.get("profile"), str) or not retry["profile"]
                        or type(retry.get("repair", 0)) is not int
                        or type(retry.get("initial_revision", 0)) is not int):
                    return False
                if (retry.get("repair", 0) != len(data.get("repairs", []))
                        or retry.get("initial_revision", 0) != len(policy["receipts"])):
                    if latest:
                        return False
                    continue
                not_before = timing(retry.get("not_before"))
                if not_before is None:
                    return False
                # A finite float can be too large for Coordinator._wait to make progress.
                delay = not_before - time.time()
                if delay - MAX_WAIT_INTERVAL == delay:
                    return False
            if latest:
                recorded = True
        return recorded

    def block_run(self, job_id, stage, code, error, *, no_retained_work=False, lease=None,
                  baseline_after_attempt=None, dispatch=None, dispatch_no_contribution=False):
        """Block a stage and its run together, owned by ``lease`` when given.

        Manual failures retain the operation marker independently of contribution evidence.
        A delivery stage that is still running may have a live writer, so it stays running (and therefore
        listed by ``interrupted_items``) until an operator attests the drain.
        An enrolled invocation's ``dispatch`` settles here too, unless a failed baseline decides that instead.
        """
        with self.db:
            self._owned(lease, job_id, dispatch=dispatch)
            if isinstance(lease, ManualLease) and lease.record["operation"]:
                self._manual_attempt(lease, job_id, stage)
                if lease.cooldown:
                    profile, reason, until = lease.cooldown
                    expiry = self._upsert_circuit(profile, reason, until)
                    self._log_attempt(job_id, stage, "circuit", f"{profile}: {reason} until {expiry}")
                metadata = lease.failure_metadata or {}
                result = lease.failed_result
                if result or metadata:
                    self._log_attempt(job_id, stage, "uncertain", json.dumps(
                        {"result": result, "metadata": metadata}, default=str))
                if code in ("KeyboardInterrupt", "SystemExit") and metadata.get("contributed") is not False:
                    self.db.execute("UPDATE stages SET error_code=?,error=? WHERE job_id=? AND stage=?",
                                    (code, error, job_id, stage))
                    self._stage_event(job_id, stage, "uncertain")
                else:
                    self._block(job_id, stage, code, error, metadata.get("contributed") is False)
                self._finish_run(job_id, "blocked", "WorkspaceDrainRequired", f"{code}: {error}")
                return
            settle = False
            if baseline_after_attempt is not None and lease and _reservation(lease)[0] == job_id:
                data = self.delivery(job_id)
                settle = self._can_settle_baseline_dispatch(
                    job_id, data, stage, baseline_after_attempt, expected_status="pending")
            row = self.db.execute("SELECT status FROM stages WHERE job_id=? AND stage=?",
                                  (job_id, stage)).fetchone()
            if row and row["status"] == "completed" and self.governing_delivery(job_id) is not None:
                # A failed cached read cannot invalidate durable completed work.
                raise StateReconciliationError(
                    f"{code}: {error}. completed delivery stage must be preserved; retry the handoff")
            if isinstance(lease, ManualLease) and row["status"] == "completed":
                self._finish_run(job_id, "blocked", code, error)
                return
            if row and row["status"] == "running" and self.governing_delivery(job_id) is not None:
                self.db.execute("UPDATE stages SET error_code=?, error=?, updated_at=? WHERE job_id=? AND stage=?",
                                (code, error, time.time(), job_id, stage))
                self._log_attempt(job_id, stage, "uncertain", f"{code}: {error}")
                self._stage_event(job_id, stage, "uncertain")
            else:
                self._block(job_id, stage, code, error, no_retained_work)
            self._finish_run(job_id, "blocked", code, error)
            if dispatch is not None and baseline_after_attempt is None:
                data, attempts = self.delivery(job_id), self.attempt_number(job_id, stage)
                policy = data["initial_repair"]
                if dispatch_no_contribution or attempts == dispatch["after_attempt"]:
                    policy["clean_retry"] = {"proof_version": 1, "stage": stage, "attempt": attempts}
                else:
                    policy.pop("clean_retry", None)
                settle = True
            if settle:
                del data["initial_repair"]["dispatch"]
                self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))

    def retire_run(self, job_id, code, error, *, lease):
        """Close an abandoned child run; a completed stage keeps its evidence and result."""
        with self.db:
            self._owned(_reservation(lease), job_id)
            self._retire_run(job_id, code, error)

    def _retire_run(self, job_id, code, error):
        stages = self.db.execute("SELECT stage,status FROM stages WHERE job_id=?", (job_id,)).fetchall()
        for stage, status in stages:
            if status in ("pending", "running"):
                self._block(job_id, stage, code, error, False)
        if stages:
            done = all(status == "completed" for _, status in stages)
            self._finish_run(job_id, "completed" if done else "blocked",
                             None if done else code, None if done else error)

    def run_phase(self, job_id, phase, *, lease=None):
        with self.db:
            self._owned(lease, job_id)
            self.db.execute("UPDATE runs SET current_stage=?,updated_at=? WHERE job_id=?",
                            (phase, time.time(), job_id))

    def _stage_event(self, job_id, stage, event):
        row = dict(self.db.execute("SELECT * FROM stages WHERE job_id=? AND stage=?",
                                   (job_id, stage)).fetchone())
        data = {k: row[k] for k in ("role", "profile", "model", "configured_profile", "configured_model",
                                    "models", "fallback_reason", "conversation_id", "evidence_id",
                                    "started_at", "finished_at", "tokens", "cost", "error_code", "error",
                                    "model_identity_source", "identity_version")}
        self.db.execute("INSERT INTO stage_events VALUES (?,?,?,?,?,?)",
                        (job_id, stage, row["attempts"], event, time.time(), json.dumps(data)))

    def close(self) -> None:
        self.db.close()

    def completed_models(self, job, lease):
        models = {r.stage: self.contributing_models(job, r.stage) for r in self.stages(job)}
        self._reconcile_model_identity(job, lease=lease, preview=models)
        return models

    def manual_database(self):
        return self.db.execute("SELECT id FROM manual_database").fetchone()[0]

    def manual(self, job):
        row = self.db.execute("SELECT data FROM manual_jobs WHERE job_id=?", (job,)).fetchone()
        if row is None:
            return None
        record = json.loads(row[0])
        if record["version"] != 1:
            raise ConfigError("unsupported manual job version")
        return record

    def is_manual(self, job):
        run = self.db.execute("SELECT source_kind FROM runs WHERE job_id=?", (job,)).fetchone()
        return (governing_lease(job) == job and not job.startswith("autofix:")
                and self.delivery(job) is None and (not run or run[0] in {"manual", "brief"})
                # Issue IDs are reserved for delivery. Only a job already saved there stays manual.
                and (not re.fullmatch(r".*:issue-[0-9]+", job, flags=re.DOTALL) or self.job(job) is not None))

    def check_delivery_id(self, job):
        """Refuse an issue ID held by manual work, even after that work completed or was retired."""
        if self.manual(job) or self.is_manual(job):
            raise StageBlocked(f"{job!r} belongs to an existing manual job, which was left unchanged. Recover it as "
                               "manual work and deliver this task from a new issue", "JobOwnershipConflict")

    def legacy_manual(self, job):
        rows = self.stages(job)
        return (self.is_manual(job) and not self.manual(job)
                and any(r.status != "completed" for r in rows)
                and (any(r.attempts or r.status in ("running", "completed") for r in rows)
                     or self.db.execute("SELECT 1 FROM attempts WHERE job_id=? AND attempt>0 UNION ALL "
                                        "SELECT 1 FROM stage_events WHERE job_id=? AND attempt>0",
                                        (job, job)).fetchone() is not None))

    def manual_reservations(self):
        for job, data in self.db.execute("SELECT job_id,data FROM manual_jobs"):
            saved = json.loads(data)
            if saved["operation"] or saved["receipt"]:
                yield job, saved

    def managed_paths(self):
        for data, in self.db.execute("SELECT data FROM deliveries"):
            if path := json.loads(data).get("workspace"):
                yield Path(path)
        for data, in self.db.execute("SELECT data FROM autofix_scans"):
            if path := json.loads(data).get("source"):
                yield Path(path).parent

    def manual_snapshot(self, job):
        return {table: [dict(row) for row in self.db.execute(
            f"SELECT * FROM {table} WHERE job_id=? ORDER BY rowid", (job,))]
            for table in ("jobs", "runs", "stages", "attempts", "stage_events", "stage_baselines")}

    def _save_manual(self, job, record):
        self.db.execute("INSERT OR REPLACE INTO manual_jobs VALUES (?,?)", (job, json.dumps(record)))

    def _manual_binding(self, binding):
        return dict(version=1, binding=binding, generation=uuid.uuid4().hex, operation=None,
                    receipt=None, retired=False, history=[])

    def _manual_admission(self, lease, binding):
        for job, in self.db.execute("SELECT job_id FROM jobs LEFT JOIN manual_jobs USING(job_id)"
                                    " WHERE manual_jobs.data IS NULL"):
            if self.legacy_manual(job):
                raise drain(job, "unbound legacy attempts require historical binding or retirement")
        if lease.record is None:
            lease.record = self._manual_binding(binding)
            self._save_manual(lease.job_id, lease.record)

    def reconcile_manual(self, lease, plan, snapshot):
        job = lease.job_id
        with self.db:
            self._owned(lease, job)
            if self.manual_database() != plan["database"] or self.manual_snapshot(job) != snapshot:
                raise ConfigError("manual checkpoint changed. Obtain a new plan")
            record = lease.record or {**self._manual_binding(plan["binding"]),
                                      "legacy_bind": plan["action"] == "bind"}
            record["history"].append(dict(manifest=plan, snapshot=snapshot, at=time.time()))
            record.update(operation=None, receipt=None, retired=plan["action"] == "retire")
            if not record["retired"]:
                record["receipt"] = dict(id=uuid.uuid4().hex, fingerprint=plan["fingerprint"])
                first = min((r for r in snapshot["stages"] if r["status"] != "completed"),
                            key=lambda r: r["seq"])
                for row in snapshot["stages"]:
                    if row["status"] == "completed":
                        continue
                    if row["status"] == "running":
                        self._block(job, row["stage"], row["error_code"] or "WorkspaceDrainRequired",
                                    row["error"] or "operator confirmed drain", False)
                    if row == first or row["status"] == "running":
                        self._log_attempt(job, row["stage"], "reconciled", json.dumps(
                            dict(snapshot=row, findings=plan["findings"], receipt=record["receipt"]["id"])))
            self._save_manual(job, record)
        return dict(job_id=job, action=plan["action"], receipt=record["receipt"])

    def _manual_attempt(self, lease, job, stage):
        if not isinstance(lease, ManualLease) and self.manual(job):
            raise StageBlocked("manual callback requires run_job admission", "LeaseLost")
        if isinstance(lease, ManualLease):
            op = lease.record["operation"]
            if (not op or op["owner"] != lease.owner or op["stage"] != stage
                    or op["generation"] != lease.record["generation"]
                    or op["attempt"] != self.attempt_number(lease.job_id, stage)):
                raise StageBlocked("manual attempt ownership lost", "LeaseLost")

    def seed_job(self, job_id: str, project: str, task: str, stages: list[dict], *,
                 source_kind: str = "brief", lease=None, manual=False, binding=None) -> None:
        """Idempotently create a job and its stage rows (existing rows untouched)."""
        with self.db:
            self._owned(lease, job_id)
            if manual:
                if not self.is_manual(job_id):
                    raise ConfigError("job ID is reserved for delivery/feedback/autofix; use submit or "
                                      "reconcile-interrupted, or a manual ID not ending in :issue-N")
                if binding is not None:
                    existing = self.job(job_id)
                    stored = [(r.stage, r.role) for r in self.stages(job_id)]
                    if existing and (existing["project"] != project or existing["task"] != task
                                     or stored and stored != [(s["stage"], s["role"]) for s in stages]):
                        raise ConfigError("manual job changed during admission")
                    self._manual_admission(lease, binding)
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
                    " model, configured_profile, configured_model, status, updated_at, identity_version,"
                    " legacy_requested_model) VALUES (?,?,?,?,?,?,?,?, 'pending', ?, 1, 0)",
                    (job_id, s["stage"], seq, s["role"], s["profile"], None, s["profile"], s.get("model"),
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

    def reassign(self, job_id, stage, profile, model, *, requested=None, lease=None):
        """Record role changes without replacing the last attempt's identity."""
        with self.db:
            self._owned(lease, job_id)
            row = self.db.execute("SELECT * FROM stages WHERE job_id=? AND stage=?", (job_id, stage)).fetchone()
            if row["status"] == "completed":
                return
            changed = row["profile"] != profile or (requested is not None and
                (row["configured_profile"], row["configured_model"]) != requested)
            if requested is not None:
                self.db.execute("UPDATE stages SET configured_profile=?, configured_model=? WHERE job_id=? AND stage=?",
                                (*requested, job_id, stage))
            if changed:
                self._log_attempt(job_id, stage, "reassigned",
                                  f"{row['profile']}/{row['model']} -> {profile}/{model}")

    def start_attempt(self, job_id: str, stage: str, *, profile=None, lease=None, dispatch=None) -> int:
        with self.db:
            self._owned(lease, job_id, dispatch=dispatch)
            if not isinstance(lease, ManualLease) and self.manual(job_id):
                raise StageBlocked("manual dispatch requires run_job admission", "LeaseLost")
            self.db.execute(
                "UPDATE stages SET status='running', profile=coalesce(?,profile), attempts=attempts+1, error=NULL,"
                " error_code=NULL, conversation_id=NULL, output=NULL, evidence_id=NULL,"
                " models=CASE WHEN attempts=0 AND models IS NULL THEN '[]' ELSE models END,"
                " model=NULL, model_identity_source=NULL, tokens=NULL, cost=NULL, log_path=NULL,"
                " started_at=?, finished_at=NULL, updated_at=?"
                " WHERE job_id=? AND stage=?",
                (profile, time.time(), time.time(), job_id, stage),
            )
            self.db.execute("UPDATE runs SET current_stage=?,updated_at=? WHERE job_id=?",
                            (stage, time.time(), job_id))
            self._stage_event(job_id, stage, "started")
            number = self.attempt_number(job_id, stage)
            if isinstance(lease, ManualLease):
                record = deepcopy(lease.record)
                if record["operation"] or record["retired"]:
                    raise StageBlocked("unsettled manual operation", "WorkspaceDrainRequired")
                if record["receipt"]:
                    record["history"].append({"consumed": record["receipt"], "at": time.time()})
                    record["receipt"] = None
                record["operation"] = dict(id=uuid.uuid4().hex, owner=lease.owner, stage=stage,
                                           attempt=number, generation=record["generation"])
                self._save_manual(job_id, record)
        if isinstance(lease, ManualLease):
            lease.record = record
        return number

    def record_conversation(self, job_id: str, stage: str, conversation_id: str, *, lease=None) -> None:
        log_path = None
        if self.path != ":memory:":
            try:
                log_path = str(Path(self.path).resolve().parent / "conversations" /
                               uuid.UUID(conversation_id).hex / "events")
            except ValueError:
                pass
        with self.db:
            self._owned(lease, job_id)
            self._manual_attempt(lease, job_id, stage)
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

    def mark_interrupted(self, job_id: str, stage: str, *, lease=None) -> None:
        with self.db:
            self._owned(lease, job_id)
            self._log_attempt(job_id, stage, "interrupted", "coordinator restarted mid-turn")

    def complete(self, job_id: str, stage: str, output: str, evidence: dict, *, lease=None, dispatch=None) -> str:
        with self.db:
            # The commit path settles an author's dispatch later, so a replaced one must refuse here.
            self._owned(lease, job_id, dispatch=dispatch if stage == "implementer" else None)
            self._manual_attempt(lease, job_id, stage)
            evidence_id = f"{job_id}:{stage}:{self.attempt_number(job_id, stage)}"
            self.db.execute(
                "UPDATE stages SET status='completed', output=?, evidence_id=?,"
                " finished_at=?, updated_at=? WHERE job_id=? AND stage=?",
                (output, evidence_id, time.time(), time.time(), job_id, stage),
            )
            self._log_attempt(job_id, stage, "completed", json.dumps(
                {**evidence, "output_sha256": hashlib.sha256(output.encode()).hexdigest()}))
            self._stage_event(job_id, stage, "finished")
            self._settle_completed_dispatch(job_id, stage, lease, dispatch)
            parent = _feedback_parent(job_id)
            if parent and stage == "diff_reviewer":
                # The parent receipt and completed verifier must survive a crash together.
                from .feedback import Finding
                data = self.delivery(parent)
                key = job_id.rsplit(":feedback:", 1)[1]
                receipt = (data or {}).get("feedback_receipts", {}).get(key, {})
                row = next(r for r in self.stages(job_id) if r.stage == stage)
                try:
                    finding = Finding(**receipt["finding"])
                    if (data.get("feedback_pending") != key or receipt.get("status") != "verifying"
                            or finding.key != key or finding.sha != row.input_sha or finding.sha != data["reviewed_sha"]
                            or Finding(**json.loads(self.job(job_id)["task"])).key != key):
                        raise ValueError("feedback input changed")
                    completion = {"evidence_id": evidence_id, "model": row.model, "verification": output}
                    if any(k in receipt and receipt[k] != value for k, value in completion.items()):
                        raise ValueError("feedback completion changed")
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise StageBlocked("feedback receipt changed before verifier completion", "FeedbackConflict") from None
                receipt.update(completion)
                data["updated_at"] = time.time()
                self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), parent))
            if isinstance(lease, ManualLease):
                record = {**lease.record, "operation": None}
                self._save_manual(job_id, record)
        if isinstance(lease, ManualLease):
            lease.record = record
        return evidence_id

    def _settle_completed_dispatch(self, job_id, stage, lease, expected):
        """A planner or reviewer leaves no artifact to commit, so its completion settles its own dispatch."""
        if stage not in ("planner", "plan_reviewer", "diff_reviewer") or not lease or _reservation(lease)[0] != job_id:
            return
        data = self.delivery(job_id) or {}
        policy = data.get("initial_repair") if not data.get("draft_url") else None
        dispatch = (policy or {}).get("dispatch")
        if (not isinstance(dispatch, dict) or dispatch != expected or policy.get("version") != 2
                or type(dispatch.get("after_attempt")) is not int
                or dispatch != {"stage": stage, "after_attempt": dispatch["after_attempt"]}
                or not 0 <= dispatch["after_attempt"] < self.attempt_number(job_id, stage)):
            return
        del policy["dispatch"]
        if policy.get("clean_retry", {}).get("stage") == stage:
            del policy["clean_retry"]
        self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))

    def block(self, job_id: str, stage: str, code: str, error: str, *, no_retained_work=False, lease=None) -> None:
        with self.db:
            self._owned(lease, job_id)
            self._block(job_id, stage, code, error, no_retained_work)

    def _block(self, job_id, stage, code, error, no_retained_work):
        row = self.db.execute("SELECT status,model,models,error_code,error FROM stages WHERE job_id=? AND stage=?",
                              (job_id, stage)).fetchone()
        if row["status"] == "blocked" and row["error_code"] == code and row["error"] == error:
            return
        # Preserve an interrupted contributor before a delivery error hides the running state.
        if row["status"] == "running" and row["model"] is None and not no_retained_work:
            models = json.loads(row["models"] or "[]")
            if None not in models:
                models.append(None)
            self.db.execute("UPDATE stages SET models=? WHERE job_id=? AND stage=?",
                            (json.dumps(models), job_id, stage))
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
            "SELECT * FROM attempts WHERE job_id=? AND stage=? ORDER BY at, rowid",
            (job_id, stage),
        ).fetchall()

    def interrupted_items(self, job_id, data=None):
        """Work that needs a drain; pass ``data`` to inspect a delivery before it is saved."""
        data = (self.delivery(job_id) or {}) if data is None else data
        rows = self.db.execute("SELECT * FROM stages WHERE status='running' ORDER BY job_id,seq").fetchall()
        items = [{k: row[k] for k in ("job_id", "stage", "conversation_id", "input_sha", "log_path")}
                 | {"attempt": row["attempts"]} for row in rows
                 if row["job_id"] == job_id or _feedback_parent(row["job_id"]) == job_id]
        checks = data.get("checks", {})
        if checks.get("status") == "running" or checks.get("timed_out"):
            item = {"checks": True, **{k: checks.get(k) for k in ("run_id", "sha", "commands")}}
            if checks.get("timed_out"):
                item["timed_out"] = True
            items.append(item)
        if marker := data.get("git_timeout"):
            items.append({"git": True, "run_id": marker["run_id"], "operation": marker["operation"]})
        return items

    def recovery_pending(self, job_id, data):
        pending = []
        for item in data.get("recovery", {}).get("items", []):
            if item.get("git"):
                advanced = False  # The recovery gate archives it once the fingerprint matches.
            elif item.get("checks"):
                advanced = data.get("checks", {}).get("run_id") != item.get("run_id")
            else:
                row = next((r for r in self.stages(item["job_id"]) if r.stage == item["stage"]), None)
                advanced = row is not None and (row.attempts > item["attempt"] or row.status == "completed")
                if _feedback_parent(item["job_id"]) == job_id:
                    key = item["job_id"][len(job_id + ":feedback:"):]
                    receipt = data.get("feedback_receipts", {}).get(key, {})
                    run = self.db.execute("SELECT error_code FROM runs WHERE job_id=?", (item["job_id"],)).fetchone()
                    advanced |= bool(receipt.get("status") == "obsolete" and run and run[0] == "ObsoleteFinding")
            if not advanced:
                pending.append(item)
        return pending

    def reconcile_interrupted(self, job_id, manifest, inspection):
        """Settle exactly the operator-attested attempts without resetting their history."""
        from .errors import ConfigError, StageBlocked
        with self.db:
            self._owned(None, job_id)
            if not re.fullmatch(r".*:issue-[0-9]+", job_id, flags=re.DOTALL):
                raise ConfigError("reconciliation requires a delivery job")
            actual = self.interrupted_items(job_id)
            supplied = [{k: v for k, v in item.items() if k not in ("findings", "no_findings")}
                        for item in manifest["items"]]
            if not actual or supplied != actual:
                raise ConfigError("interrupted manifest changed; obtain a new plan")
            for item in actual:
                target = item.get("job_id", job_id)  # Checks and Git belong to the delivery itself.
                if (governing_lease(target) != job_id
                        or target != job_id and _feedback_parent(target) != job_id):
                    raise StageBlocked("interrupted item is not governed by this delivery", "LeaseLost")
                self._check_target_owner(None, target)
            data = self.delivery(job_id)
            policy = data.get("initial_repair") if not data.get("draft_url") else None
            if policy and len(actual) != 1:
                raise ConfigError("enrolled recovery requires exactly one interrupted item")
            at = time.time()
            receipt = {**inspection, "at": at, "worker_drain": manifest["worker_drain"],
                       "reason": manifest["reason"], "items": actual}
            # The complete prior checkpoint stays in history when another interruption occurs.
            if data.get("recovery"):
                data.setdefault("recoveries", []).append(data.pop("recovery"))
            for item in manifest["items"]:
                if item.get("git"):
                    marker = data["git_timeout"]
                    dispatch = (policy or {}).get("dispatch")
                    if (len(actual) == 1 and isinstance(dispatch, dict) and marker.get("pending") is True
                            and marker["operation"] == item["operation"] == "stage-baseline"
                            and marker["run_id"] == item["run_id"]
                            and self._can_settle_baseline_dispatch(
                                job_id, data, dispatch.get("stage"), dispatch.get("after_attempt"),
                                expected_status="blocked")):
                        policy.pop("dispatch")
                    receipt["git_timeout"] = data.pop("git_timeout")
                    # An inspection, or the timeout that replaced it, is no proof that the author's work was settled.
                    inspection_only = marker.get("inspection") is True or marker["operation"] in INSPECTIONS
                    if (dispatch and dispatch["stage"] == "implementer" and not policy.get("commit_intent")
                            and not inspection_only):
                        row = next(r for r in self.stages(job_id) if r.stage == "implementer")
                        if row.status == "completed" and row.attempts > dispatch["after_attempt"]:
                            # The author finished; only the factory's own Git work was interrupted.
                            policy.pop("dispatch")
                    continue
                if item.get("checks"):
                    receipt["checks"] = deepcopy({k: v for k, v in data["checks"].items() if k != "reconciled"})
                    data["checks"].pop("timed_out", None)
                    data["checks"].update(status="interrupted", reconciled=receipt)
                    continue
                jid, stage = item["job_id"], item["stage"]
                row = dict(self.db.execute("SELECT * FROM stages WHERE job_id=? AND stage=?", (jid, stage)).fetchone())
                detail = {**receipt, "snapshot": row,
                          "attempt_history": {"job_id": jid, "stage": stage, "through_attempt": row["attempts"]},
                          "findings": item.get("findings"), "no_findings": item.get("no_findings", False)}
                self._log_attempt(jid, stage, "reconciled", json.dumps(detail))
                reviewer = row["role"] in ("plan_reviewer", "diff_reviewer", "verifier")
                self._block(jid, stage, "WorkspaceDrainRequired", "interrupted work reconciled by operator", reviewer)
                if reviewer:
                    # Legacy reviewer aliases prove no identity; the discarded snapshot keeps them.
                    models = ([m for m in json.loads(row["models"] or "[]") if m is not None]
                              if row["identity_version"] else [])
                    self.db.execute("UPDATE stages SET models=?,identity_version=1 WHERE job_id=? AND stage=?",
                                    (json.dumps(models), jid, stage))
                if policy:
                    policy["clean_retry"] = {"proof_version": 1, "stage": stage, "attempt": row["attempts"]}
                    if policy.get("dispatch", {}).get("stage") == stage:
                        policy.pop("dispatch")
            for child in {item["job_id"] for item in actual if item.get("job_id", job_id) != job_id}:
                self._finish_run(child, "blocked", "WorkspaceDrainRequired", "interrupted work reconciled by operator")
            if policy:
                policy["drain_required"] = False
            data.pop("interrupted_items", None)
            if data.get("error_code") == "SCMAuthRequired" and not data.get("draft_url"):
                # Clearing the code must not let publication adopt a remote without a saved intent.
                data["auth_recovery"] = True
            data.update(status="blocked", error_code=None, error="interrupted work reconciled; resubmit to resume",
                        recovery=receipt)
            self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))
            self._finish_run(job_id, "blocked", None, data["error"])
            return data

    def delivery(self, job_id: str) -> dict | None:
        row = self.db.execute("SELECT data FROM deliveries WHERE job_id=?", (job_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def governing_delivery(self, job_id):
        """The delivery whose checkout a job writes to: its own, or its feedback parent's."""
        return self.delivery(job_id) or self.delivery(governing_lease(job_id))

    def requirements_checkpoint(self, job_id):
        job = self.job(job_id)
        stages = [dict(row) for row in self.db.execute(
            "SELECT * FROM stages WHERE job_id=? ORDER BY seq", (job_id,))]
        evidence = [self.delivery(job_id), dict(job) if job else None, stages]
        return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()

    def reconcile_review(self, job_id, owner, inspection, attestation):
        """Archive an exact unusable review without changing the artifact or repair ledger."""
        from .errors import StageBlocked
        with self.db:
            self._owned((job_id, owner), job_id, begin="EXCLUSIVE")
            data = self.delivery(job_id)
            if (self.requirements_checkpoint(job_id) != inspection["checkpoint"]
                    or self.feature_member(data["issue_identity"])
                    or self.finding_for_issue(data["issue_identity"])):
                raise StageBlocked("recovery evidence or source association changed; inspect again",
                                   "ReviewRecoveryConflict")
            stage = inspection["stage"]
            row = dict(self.db.execute("SELECT * FROM stages WHERE job_id=? AND stage=?",
                                       (job_id, stage)).fetchone())
            baseline = self.db.execute("SELECT * FROM stage_baselines WHERE job_id=? AND stage=?",
                                       (job_id, stage)).fetchone()
            receipt = {**inspection, **attestation, "at": time.time(), "snapshot": row,
                       "baseline": dict(baseline) if baseline else None,
                       "attempt_history": {"job_id": job_id, "stage": stage, "through_attempt": row["attempts"]},
                       "items": [{k: row[k] for k in ("job_id", "stage", "conversation_id", "input_sha", "log_path")}
                                 | {"attempt": row["attempts"]}]}
            self._log_attempt(job_id, stage, "review_reconciled", json.dumps(receipt))
            data.setdefault("review_recoveries", []).append(receipt)
            data.update(status="pending", error=None, error_code=None, recovery=receipt, updated_at=time.time())
            # The discarded review cannot contribute to a new review. Authors and all repair receipts survive.
            self.db.execute(
                "UPDATE stages SET status='pending',conversation_id=NULL,evidence_id=NULL,output=NULL,"
                " model=NULL,model_identity_source=NULL,models='[]',identity_version=1,"
                " tokens=NULL,cost=NULL,log_path=NULL,started_at=NULL,finished_at=NULL,"
                " fallback_reason=NULL,error=NULL,error_code=NULL,updated_at=? WHERE job_id=? AND stage=?",
                (time.time(), job_id, stage))
            self.db.execute("DELETE FROM stage_baselines WHERE job_id=? AND stage=?", (job_id, stage))
            self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))
            self.db.execute("UPDATE runs SET status='pending',current_stage=?,finished_at=NULL,"
                            " error=NULL,error_code=NULL,updated_at=? WHERE job_id=?", (stage, time.time(), job_id))
            self._check_owner((job_id, owner))
            return data

    def retry_requirements(self, job_id, owner, checkpoint, snapshot, task, reason):
        """Retire one requirements revision without discarding work or replenishing its budget."""
        from .errors import StageBlocked
        with self.db:
            self._owned((job_id, owner), job_id, begin="EXCLUSIVE")
            data = self.delivery(job_id)
            if (self.requirements_checkpoint(job_id) != checkpoint
                    or self.feature_member(data["issue_identity"])
                    or self.finding_for_issue(data["issue_identity"])):
                raise StageBlocked("retry evidence or source association changed; inspect again",
                                   "RequirementsRetryConflict")
            policy = data["initial_repair"]
            if len(policy["receipts"]) >= policy["limit"]:
                raise StageBlocked("initial delivery exhausted its persisted repair budget",
                                   "InitialRepairBudgetExhausted")
            rows = {r["stage"]: dict(r) for r in self.db.execute(
                "SELECT * FROM stages WHERE job_id=?", (job_id,))}
            policy["receipts"].append({
                "key": checkpoint, "round": len(policy["receipts"]) + 1,
                "phase": "normal" if len(policy["receipts"]) < 3 else "buffer",
                "stage": "requirements", "kind": "requirements", "at": time.time(),
                "input": {"from_snapshot": data["issue_snapshot"], "to_snapshot": snapshot,
                          "task": data["task"], "reason": reason},
                "checks": data.get("checks"), "reviewed_sha": data.get("reviewed_sha"),
                "snapshots": rows,
                "checkpoint": {k: policy[k] for k in ("active", "commit_intent", "revise_from") if k in policy},
            })
            if len(json.dumps(policy["receipts"], ensure_ascii=False)) > 200_000:
                raise StageBlocked("complete requirements history exceeds the prompt budget",
                                   "InitialRepairHistoryTooLarge")
            for key in ("active", "commit_intent", "revise_from", "clean_retry"):
                policy.pop(key, None)
            data.update(task=task, issue_snapshot=snapshot, status="pending", error=None, error_code=None,
                        updated_at=time.time())
            for key in ("checks", "reviewed_sha", "interrupted_error"):
                data.pop(key, None)
            # Attempts, effective contributor identities and their original evidence remain intact.
            self.db.execute(
                "UPDATE stages SET status='pending',conversation_id=NULL,evidence_id=NULL,output=NULL,"
                " input_sha=NULL,model=NULL,model_identity_source=NULL,tokens=NULL,cost=NULL,log_path=NULL,"
                " models=CASE WHEN role IN ('planner','implementer') THEN models ELSE '[]' END,"
                " started_at=NULL,finished_at=NULL,fallback_reason=NULL,error=NULL,error_code=NULL,updated_at=?"
                " WHERE job_id=?", (time.time(), job_id))
            self.db.execute("DELETE FROM stage_baselines WHERE job_id=?", (job_id,))
            self.db.execute("UPDATE jobs SET task=? WHERE job_id=?", (task, job_id))
            self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))
            self.db.execute("UPDATE runs SET status='pending',current_stage='planner',finished_at=NULL,"
                            " error=NULL,error_code=NULL,updated_at=? WHERE job_id=?", (time.time(), job_id))
            self._check_owner((job_id, owner))
            return data

    def save_delivery(self, job_id: str, data: dict, *, restart_owner=None, owner=None, expected=None,
                      retire=None) -> None:
        """Save a delivery; with ``expected``, only over exactly that durable record.

        ``retire`` is the (job, code, error) of a feedback child to close in the same transaction.
        """
        now = time.time()
        data.setdefault("created_at", now)
        data["updated_at"] = now
        with self.db:
            reservation = (job_id, owner or restart_owner) if owner or restart_owner else None
            self._owned(reservation, job_id)
            if expected is not None and not same_delivery(self.delivery(job_id) or {}, expected):
                raise StateReconciliationError("saved delivery changed after it was read; the newer record was kept")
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
                # The replacement checkout needs its own baseline; keep contributor and attempt history.
                self.db.execute("DELETE FROM stage_baselines WHERE job_id=?", (job_id,))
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
            if retire is not None:
                self._check_target_owner(reservation, retire[0])
                self._retire_run(*retire)

    def completion_proof(self, job_id, stage, number, sha, output):
        """The finish event of the attempt that returned exactly this output for this input, or None."""
        try:
            attempt, = [json.loads(a["detail"]) for a in self.attempt_log(job_id, stage)
                        if a["outcome"] == "completed" and a["attempt"] == number]
            finished, = [json.loads(data) for data, in self.db.execute(
                "SELECT data FROM stage_events WHERE job_id=? AND stage=? AND event='finished' AND attempt=?",
                (job_id, stage, number))]
            finished["models"] = json.loads(finished["models"])
            if (finished["evidence_id"] == f"{job_id}:{stage}:{number}"
                    and finished["model"] == attempt["model"] and attempt["input_sha"] == sha
                    and hashlib.sha256(output.encode()).hexdigest() == attempt["output_sha256"]):
                return finished
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
        return None

    def completed_review(self, row, sha, stage="diff_reviewer", *, retiring=False):
        """Bind a completed role to its finished attempt. A retired review contributes no identity."""
        finished = self.completion_proof(row.job_id, row.stage, row.attempts, sha, row.output)
        if (not finished or row.stage != stage or row.status != "completed" or row.input_sha != sha
                or row.evidence_id != finished["evidence_id"] or row.model != finished["model"]):
            return False
        try:
            models = self.contributing_models(row.job_id, row.stage)
        except (TypeError, ValueError):
            return False
        return retiring or bool(models and None not in models and models == finished["models"])

    def check_recorded_verifier(self, job_id, data):
        """Validate outstanding receipts before a watchdog write, cached verifier reuse or repair admission."""
        from .delivery import approved
        from .feedback import Finding
        receipts = data.get("feedback_receipts", {})
        repair = data.get("repair")
        if repair:
            keys = {repair["receipt"]}
        else:
            keys = {key for key, receipt in receipts.items() if receipt.get("status") in ("verifying", "exhausted")}
            if data.get("feedback_pending"):
                keys.add(data["feedback_pending"])
        for key in keys:
            receipt = receipts.get(key, {})
            child = f"{job_id}:feedback:{key}"
            rows = self.stages(child)
            attempts = self.attempt_log(child, "diff_reviewer")
            finished = self.db.execute(
                "SELECT 1 FROM stage_events WHERE job_id=? AND stage='diff_reviewer' AND event='finished' LIMIT 1",
                (child,)).fetchone()
            active = bool(repair and repair["receipt"] == key)
            statuses = ("confirmed",) if active else ("verifying", "exhausted")
            sha = repair["from_sha"] if active else data["reviewed_sha"]
            try:
                finding = Finding(**receipt["finding"])
                job = self.job(child)
                if (receipt.get("status") not in statuses or finding.key != key
                        or finding.sha != sha
                        or (rows or attempts) and not job
                        or job and Finding(**json.loads(job["task"])).key != key):
                    raise ValueError("finding differs from its verification input")
                completed = (active or receipt.get("status") == "exhausted" or any(field in receipt for field in ("evidence_id", "model", "verification"))
                             or any(row.status == "completed" for row in rows)
                             or any(a["outcome"] == "completed" for a in attempts) or finished is not None)
                if not completed:
                    continue
                row, = rows
                if (receipt.get("status") not in statuses
                        or not self.completed_review(row, sha) or active and not approved(row.output or "")
                        or row.evidence_id != receipt.get("evidence_id")
                        or row.model != receipt.get("model") or row.output != receipt.get("verification")):
                    raise ValueError("completed verifier differs from its receipt")
            except (KeyError, TypeError, ValueError, AttributeError):
                raise StageBlocked("completed feedback verifier evidence is missing or changed; restore it before "
                                   "retrying", "FeedbackConflict") from None

    def start_repair(self, job_id, data, owner, *, expected):
        """Consume a receipt/budget and invalidate old role inputs in one owned transaction.

        ``expected`` is the whole delivery that ``data`` was proposed from.
        """
        from .errors import StageBlocked
        with self.db:
            self._owned((job_id, owner), job_id)
            saved = self.delivery(job_id)
            key = data["repair"]["receipt"]
            if (saved.get("feedback_pending") != key or saved.get("repair")
                    or len(data["repairs"]) != len(saved.get("repairs", [])) + 1):
                raise StageBlocked("feedback receipt was already consumed", "FeedbackConflict")
            receipt = data["feedback_receipts"][key]
            selected = [dict(receipt, status="verifying"), data["repair"]["prior_checks"]]
            current = [saved.get("feedback_receipts", {}).get(key), saved.get("checks")]
            if (receipt.get("status") != "confirmed"
                    or json.dumps(current, sort_keys=True) != json.dumps(selected, sort_keys=True)):
                raise StageBlocked("feedback receipt or prior checks changed", "FeedbackConflict")
            if not same_delivery(saved, expected):
                raise StateReconciliationError("saved delivery changed before repair admission; the newer record was kept")
            limit = saved.get("repair_limit")
            if type(limit) is not int or limit < 0:
                raise StageBlocked("saved repair limit is not a nonnegative integer; restore it before retrying",
                                   "FeedbackConflict")
            if len(saved.get("repairs", [])) >= limit:
                raise StageBlocked("confirmed finding remains; repair budget exhausted", "RepairBudgetExhausted")
            review = next(r for r in self.stages(job_id) if r.stage == "diff_reviewer")
            from .delivery import approved
            if (review.evidence_id != data["repair"]["prior_review_evidence"]
                    or review.output != data["repair"].get("prior_review_approval")
                    or not self.completed_review(review, data["repair"]["from_sha"])
                    or not approved(review.output or "")):
                raise StageBlocked("repair prior approval changed", "FeedbackConflict")
            # The proposed receipt carries the verifier result that this admission relies on.
            self.check_recorded_verifier(job_id, data)
            self.db.execute(
                "UPDATE stages SET status='pending', conversation_id=NULL, evidence_id=NULL,"
                " output=NULL, input_sha=NULL, model=NULL, model_identity_source=NULL,"
                " models=CASE WHEN stage='implementer' THEN models ELSE '[]' END,"
                " fallback_reason=NULL, error=NULL, error_code=NULL, updated_at=?"
                " WHERE job_id=? AND stage IN ('implementer','diff_reviewer')", (time.time(), job_id),
            )
            self.db.execute("DELETE FROM stage_baselines WHERE job_id=? AND stage IN ('implementer','diff_reviewer')", (job_id,))
            self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))

    def record_initial_review(self, job_id, owner, stage, expected):
        """Persist validated dispositions for one exact review under the owning lease."""
        from .delivery import approved
        from .review_progress import validate
        from .errors import StageBlocked
        with self.db:
            self._owned((job_id, owner), job_id, begin="EXCLUSIVE")
            data = self.delivery(job_id)
            row = next(r for r in self.stages(job_id) if r.stage == stage)
            if (row.status != "completed" or stage not in ("plan_reviewer", "diff_reviewer")
                    or set(expected) != {"attempts", "input_sha", "evidence_id", "output"}
                    or not row.input_sha or not row.evidence_id
                    or not (approved(row.output or "") or approved(row.output or "", "REJECT"))
                    or {k: getattr(row, k) for k in expected} != expected):
                raise StageBlocked("review evidence changed before progress admission", "InitialRepairConflict")
            report = validate(data["initial_repair"], stage, row.input_sha, row.output or "")
            reviews = data["initial_repair"].setdefault("reviews", [])
            if not any(item["evidence_id"] == row.evidence_id for item in reviews):
                reviews.append({"stage": stage, "input_sha": row.input_sha, "evidence_id": row.evidence_id,
                                "approved": approved(row.output or ""), "progress": report,
                                "content_identity": data["initial_repair"].get("diff_inputs", {}).get(row.input_sha)
                                if stage == "diff_reviewer" else None})
            self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))
            self._check_owner((job_id, owner))
            return data

    def start_initial_repair(self, job_id, owner, stage, expected, *, source_snapshot,
                             source_finding=None, malformed=False):
        """Claim one exact failure and retire its inputs under the owning lease."""
        from .errors import StageBlocked
        from .delivery import approved
        from .review_progress import validate
        key = hashlib.sha256(json.dumps([stage, expected], sort_keys=True).encode()).hexdigest()
        with self.db:
            # Reader contention must settle before the lease decision, not at COMMIT.
            self._owned((job_id, owner), job_id, begin="EXCLUSIVE")
            data = self.delivery(job_id)
            policy = data.get("initial_repair")
            if not policy or policy.get("version") != 2 or data.get("draft_url") or data.get("repair"):
                raise StageBlocked("initial repair requires an enrolled unpublished delivery", "InitialRepairConflict")
            if not source_snapshot or data.get("issue_snapshot") != source_snapshot:
                raise StageBlocked("validated source snapshot changed before repair admission", "RequirementsChanged")
            if source_finding != self.finding_for_issue(data["issue_identity"]):
                raise StageBlocked("validated finding changed before repair admission", "StaleVerification")
            if source_finding and (source_finding["source_sha"] != data["base_sha"]
                    or source_finding["fingerprint"] != data.get("autofix_fingerprint")
                    or source_finding.get("evidence", {}).get("evidence_id") != data.get("autofix_evidence_id")):
                raise StageBlocked("finding differs from the initial delivery source", "StaleVerification")
            receipts = policy["receipts"]
            if any(r["key"] == key for r in receipts):
                return data
            rows = {r["stage"]: dict(r) for r in self.db.execute(
                "SELECT * FROM stages WHERE job_id=?", (job_id,))}
            report, format_error = None, None
            if stage == "checks":
                if expected.get("timed_out"):
                    raise StageBlocked("timed-out checks need an explicit workspace drain", "WorkspaceDrainRequired")
                if malformed or data.get("checks") != expected or expected.get("status") != "failed":
                    raise StageBlocked("failed check input changed", "InitialRepairConflict")
                affected = ("implementer", "diff_reviewer")
                source_sha = expected["sha"]
                if source_sha != policy.get("owned_head") or expected.get("commands") != policy["commands"]:
                    raise StageBlocked("failed checks do not match the owned artifact", "InitialRepairConflict")
            else:
                if stage not in ("plan_reviewer", "diff_reviewer"):
                    raise StageBlocked("unsupported initial review", "InitialRepairConflict")
                row = rows[stage]
                actual = {k: row[k] for k in ("attempts", "input_sha", "evidence_id", "output")}
                reject = approved(row["output"] or "", "REJECT")
                try:
                    report = validate(policy, stage, row["input_sha"], row["output"] or "")
                except ValueError as exc:
                    format_error = str(exc)
                if (actual != expected or row["status"] != "completed" or not row["input_sha"]
                        or not row["evidence_id"] or (approved(row["output"] or "") and not format_error)
                        or malformed != (not reject or bool(format_error))):
                    raise StageBlocked("rejected review input changed", "InitialRepairConflict")
                affected = ((stage,) if malformed else ("planner", "plan_reviewer", "implementer", "diff_reviewer")
                            if stage == "plan_reviewer" else ("implementer", "diff_reviewer"))
                source_sha = row["input_sha"] if stage == "diff_reviewer" else None
                if stage == "plan_reviewer":
                    if row["input_sha"] != hashlib.sha256((rows["planner"]["output"] or "").encode()).hexdigest():
                        raise StageBlocked("reviewed plan changed", "InitialRepairConflict")
                elif (data.get("checks", {}).get("status") != "passed"
                      or data["checks"]["sha"] != source_sha or policy.get("owned_head") != source_sha):
                    raise StageBlocked("reviewed commit changed", "InitialRepairConflict")
            if any(rows[s]["status"] == "running" for s in affected):
                raise StageBlocked("interrupted writer needs an explicit drain", "WorkspaceDrainRequired")
            if len(receipts) >= policy["limit"]:
                raise StageBlocked("initial delivery exhausted its persisted repair budget", "InitialRepairBudgetExhausted")
            receipts.append({"key": key, "round": len(receipts) + 1,
                "phase": "normal" if len(receipts) < 3 else "buffer", "stage": stage,
                "kind": "format" if malformed else "reject", "input": expected,
                "progress": report if not malformed else None, "format_error": format_error,
                "content_identity": policy.get("diff_inputs", {}).get(expected.get("input_sha"))
                if stage == "diff_reviewer" else None,
                "checks": data.get("checks"),
                "snapshots": {s: rows[s] for s in affected}, "at": time.time()})
            policy["active"] = key
            policy.pop("clean_retry", None)
            if source_sha and not malformed:
                policy["owned_head"] = source_sha
                policy["revise_from"] = source_sha
            if not malformed:
                data.pop("checks", None)
                data.pop("reviewed_sha", None)
                policy.pop("commit_intent", None)
            for target in affected:
                self.db.execute(
                    "UPDATE stages SET status='pending',conversation_id=NULL,evidence_id=NULL,output=NULL,"
                    " input_sha=NULL,model=NULL,model_identity_source=NULL,"
                    " models=CASE WHEN role IN ('planner','implementer') THEN models ELSE '[]' END,"
                    " tokens=NULL,cost=NULL,log_path=NULL,started_at=NULL,finished_at=NULL,"
                    " fallback_reason=NULL,error=NULL,error_code=NULL,updated_at=? WHERE job_id=? AND stage=?",
                    (time.time(), job_id, target))
                self.db.execute("DELETE FROM stage_baselines WHERE job_id=? AND stage=?", (job_id, target))
            data.update(status="pending", error=None, error_code=None)
            data.pop("interrupted_error", None)
            self.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job_id))
            self._check_owner((job_id, owner))
            return data

    def bind_input(self, job_id: str, stage: str, sha: str, *, lease=None) -> None:
        """Write the immutable review input before invoking the reviewer."""
        with self.db:
            self._owned(lease, job_id)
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
            self._owned(_reservation(reservation), f"autofix:{project}:scan")
            self.db.execute("INSERT INTO autofix_scans VALUES (?,?) ON CONFLICT(project)"
                            " DO UPDATE SET data=excluded.data", (project, json.dumps(data)))

    def save_finding(self, data, reservation, *, observation=False, scan=None):
        from .errors import StageBlocked
        with self.db:
            self._owned(_reservation(reservation), f"autofix:{data['project']}:scan")
            saved = (self.finding_by_signal(data["project"], data["fingerprint"])
                     if observation else self.finding(data["fingerprint"]))
            if saved:
                self._check_target_owner(_reservation(reservation), f"autofix:{saved['project']}:scan")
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
            self._owned(lease, ("feature", feature_id))
            self._save_feature(feature_id, data, lease=lease)
            if mirror:
                self._finish_mirror(*mirror, feature_id=feature_id)

    def block_feature_if_current(self, feature_id, expected, code, error):
        with self.write_guards([feature_id]), self.db:
            self._owned(None, ("feature", feature_id))
            current = self.feature(feature_id)
            if current == expected:
                current.update(status="blocked", error_code=code, error=error)
                self._save_feature(feature_id, current)
            return current

    def capture_baseline(self, job_id, stage, sha, *, lease=None):
        with self.db:
            self._owned(lease, job_id)
            current = next(r for r in self.stages(job_id) if r.stage == stage)
            models = current.models or ("[null]" if current.attempts else "[]")
            self.db.execute("INSERT INTO stage_baselines (job_id,stage,sha,models,captured_attempt) VALUES (?,?,?,?,?)",
                            (job_id, stage, sha, models, current.attempts))

    def restore_baseline_models(self, job_id, stage, models, *, lease=None):
        with self.db:
            self._owned(lease, job_id)
            self.db.execute("UPDATE stages SET models=?,model=NULL,model_identity_source=NULL WHERE job_id=? AND stage=?",
                            (models, job_id, stage))

    def _save_feature(self, feature_id, data, *, lease=None):
        self._check_target_owner(lease, ("feature", feature_id))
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

    def start_mirror(self, feature_id, slot, target, *, lease=None):
        token = uuid.uuid4().hex
        with self.db:
            self._owned(lease, ("feature", feature_id))
            self.db.execute("INSERT INTO mirror_attempts VALUES (?,?,?,?,'pending',NULL)",
                            (token, feature_id, slot, target))
        return token

    def settle_mirror(self, feature_id, token, status, evidence=None, *, lease=None):
        with self.db:
            self._owned(lease, ("feature", feature_id))
            self._finish_mirror(token, status, evidence, feature_id=feature_id)

    def _finish_mirror(self, token, status, evidence=None, *, feature_id):
        from .errors import StageBlocked
        row = self.db.execute("SELECT feature_id FROM mirror_attempts WHERE token=?", (token,)).fetchone()
        if row and row[0] != feature_id:
            raise StageBlocked("mirror attempt belongs to another feature", "LeaseLost")
        self.db.execute(
            "UPDATE mirror_attempts SET status=?, evidence=? WHERE token=? AND feature_id=? AND status='pending'",
            (status, evidence, token, feature_id),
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
