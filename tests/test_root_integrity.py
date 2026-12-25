"""Independent restoration-race controls; all agents/SCM are local fixtures."""
import json
import sqlite3
from contextlib import contextmanager

import pytest

from oh_factory.errors import StateReconciliationError
from oh_factory.delivery import Delivery
from test_delivery import delivery, submit
from test_watchdog_status import handoff
from test_feedback import interrupted_repair, finding, publish, repair
from test_gate_drain import JOB, evidence, writes
from test_publication_completion import refused_after_review
from test_initial_repair import initial


def test_prior_commands_cannot_be_removed_from_only_active_repair(delivery, monkeypatch):
    env, _ = interrupted_repair(delivery, monkeypatch)
    env[2].status_calls = []
    saved = env[1].delivery(JOB)
    assert saved["repair"]["prior_checks"]["commands"]
    saved["repair"]["prior_checks"].update(commands=[], results=[])
    env[1].save_delivery(JOB, saved)
    calls, written = list(env[3].calls), writes(env)
    result = submit(env)
    assert result["error_code"] == "FeedbackConflict", result
    assert env[3].calls == calls and writes(env) == written


def test_saved_commit_refuses_missing_implementation_before_dispatch(handoff, monkeypatch):
    env = handoff
    workspace = refused_after_review(env, monkeypatch, lambda ws: (ws / "late.txt").write_text("late"))
    (workspace / "late.txt").unlink()
    assert env[1].delivery(JOB)["checks"]["status"] == "passed"
    with env[1].db:
        env[1].db.execute("UPDATE stages SET status='pending', output=NULL, evidence_id=NULL WHERE job_id=? AND stage='implementer'", (JOB,))
    calls, written = list(env[3].calls), writes(env)
    result = submit(env)
    assert env[3].calls == calls and writes(env) == written
    assert result["error_code"], result


def test_publication_guard_requires_current_review_row(handoff, monkeypatch):
    env, guard, touched = handoff, Delivery._publication_guard, []
    @contextmanager
    def changed(self, issue, data, workspace, sha, review, checks, lease, **kwargs):
        if not touched:
            touched.append(True)
            with self.store.db:
                self.store.db.execute("UPDATE stages SET status='pending', output=NULL, evidence_id=NULL WHERE job_id=? AND stage='diff_reviewer'", (JOB,))
        with guard(self, issue, data, workspace, sha, review, checks, lease, **kwargs) as fresh:
            yield fresh
    monkeypatch.setattr(Delivery, "_publication_guard", changed)
    result = submit(env)
    assert touched
    assert result["error_code"] == "PublicationBlocked", result
    assert writes(env)[:3] == (0, 0, 0)


def test_feedback_cannot_overwrite_changed_atomic_receipt(handoff, monkeypatch):
    env = handoff
    publish(env)
    env[2].findings = [finding(env)]
    repair(env)
    finish, changed = env[1].finish_run, []
    def mutate(job, *args, **kwargs):
        result = finish(job, *args, **kwargs)
        if ":feedback:" in job and not changed:
            saved = env[1].delivery(JOB)
            key = saved["feedback_pending"]
            saved["feedback_receipts"][key]["verification"] = "restored different result"
            with env[1].db:
                env[1].db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(saved), JOB))
            changed.append((key, writes(env)))
        return result
    monkeypatch.setattr(env[1], "finish_run", mutate)
    calls, written = list(env[3].calls), writes(env)
    result = submit(env)
    assert changed and result["error_code"] == "FeedbackConflict", result
    # Withdrawal of the old watchdog approval happens before the injected mutation.
    assert env[3].calls == calls + ["diff_reviewer"] and writes(env) == changed[0][1]
    assert writes(env)[:3] == written[:3]
    saved = env[1].delivery(JOB)
    assert saved["feedback_receipts"][changed[0][0]]["verification"] == "restored different result"
    assert not saved.get("repairs")


def test_committed_post_author_clear_is_not_recreated(handoff, monkeypatch):
    env = handoff
    workspace = refused_after_review(env, monkeypatch, lambda ws: (ws / "late.txt").write_text("late"))
    (workspace / "late.txt").unlink()
    save, seen = env[1].save_delivery, []
    def lost(job, data, **kwargs):
        previous = env[1].delivery(job)
        hit = not seen and previous.get("git_timeout", {}).get("operation") == "post-author" and "git_timeout" not in data
        result = save(job, data, **kwargs)
        if hit:
            seen.append(True)
            raise sqlite3.OperationalError("fixture lost clear reply")
        return result
    monkeypatch.setattr(env[1], "save_delivery", lost)
    try:
        submit(env)
    except StateReconciliationError:
        pass
    assert seen and "git_timeout" not in env[1].delivery(JOB)


@pytest.mark.parametrize("unreadable", [False, True])
def test_committed_review_progress_is_not_erased(initial, monkeypatch, unreadable):
    env = initial[0]
    record, read, seen = env[1].record_initial_review, env[1].delivery, []
    def lost(*args, **kwargs):
        result = record(*args, **kwargs)
        seen.append(result["initial_repair"]["reviews"])
        raise sqlite3.OperationalError("fixture lost progress reply")
    def unavailable(*args, **kwargs):
        if seen and unreadable:
            raise sqlite3.OperationalError("fixture unavailable readback")
        return read(*args, **kwargs)
    monkeypatch.setattr(env[1], "record_initial_review", lost)
    monkeypatch.setattr(env[1], "delivery", unavailable)
    try:
        submit(env)
    except StateReconciliationError:
        pass
    assert len(seen) == 1
    with sqlite3.connect(env[0].state_db) as db:
        saved = json.loads(db.execute("SELECT data FROM deliveries WHERE job_id=?", (JOB,)).fetchone()[0])
    assert saved["initial_repair"]["reviews"] == seen[0]
