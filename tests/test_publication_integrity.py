"""Durable evidence must survive changes at coordination boundaries."""
import json
import sqlite3
from pathlib import Path

import pytest

from oh_factory.errors import StageBlocked, StateReconciliationError
from test_baseline_drain import fail_once, prepare_reset
from test_delivery import delivery, submit
from test_feedback import finding, publish, repair
from test_git_drain import JOB
from test_initial_repair import initial
from test_publication_completion import refused_after_review
from test_source_check import aborted


def test_reset_refuses_changed_dispatch(delivery):
    prepare_reset(delivery, "enrolled")
    store = delivery[1]
    changed = {"stage": "implementer", "after_attempt": 17}

    def rewrite(workspace):
        saved = store.delivery(JOB)
        saved["initial_repair"]["dispatch"] = changed
        with store.db:
            store.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(saved), JOB))
        (workspace / "keep").touch()

    fail_once(delivery, rewrite)
    with pytest.raises(StateReconciliationError):
        submit(delivery)
    saved = store.delivery(JOB)
    assert saved["initial_repair"]["dispatch"] == changed
    assert "git_timeout" not in saved and delivery[3].calls.count("implementer") == 1
    assert (Path(saved["workspace"]) / "keep").exists()


@pytest.mark.parametrize("change", ["receipt", "checks"])
def test_admission_compares_pending_evidence(delivery, monkeypatch, change):
    publish(delivery)
    _, store, scm, agents, _ = delivery
    scm.findings = [finding(delivery)]
    repair(delivery)
    start = store.start_repair
    before = []

    def changed(job, proposed, owner, **kwargs):
        saved = store.delivery(job)
        if change == "receipt":
            saved["feedback_receipts"][saved["feedback_pending"]]["model"] = "changed"
        else:
            saved["checks"].update(commands=[], results=[])
        store.save_delivery(job, saved, owner=owner)
        before.append((saved, store.stages(job)))
        start(job, proposed, owner, **kwargs)

    monkeypatch.setattr(store, "start_repair", changed)
    calls = list(agents.calls)
    assert submit(delivery)["error_code"] == "FeedbackConflict"
    saved = store.delivery(JOB)
    assert agents.calls == calls + ["diff_reviewer"] and not saved.get("repairs")
    assert store.stages(JOB) == before[0][1]
    for field in ("feedback_pending", "feedback_receipts", "checks"):
        assert saved[field] == before[0][0][field]


@pytest.mark.parametrize("fault", ["rollback", "reload", "release", "reload+release", "lease"])
def test_progress_save_uncertainty(initial, monkeypatch, fault):
    env = initial[0]
    store = env[1]
    record, read, release = store.record_initial_review, store.delivery, store.release
    seen = []

    def fail_save(*args):
        if fault == "rollback":
            try:
                return aborted(store, "deliveries", lambda: record(*args), "progress")
            finally:
                seen.append("save")
        record(*args)
        seen.append("save")
        raise sqlite3.OperationalError("progress")

    def reload(job):
        if seen:
            seen.append("read")
            if fault in ("reload", "reload+release"):
                raise sqlite3.OperationalError("read")
            if fault == "lease":
                raise StageBlocked("lost", "LeaseLost")
        return read(job)

    def fail_release(*args):
        release(*args)
        seen.append("release")
        raise sqlite3.OperationalError("release")

    monkeypatch.setattr(store, "record_initial_review", fail_save)
    monkeypatch.setattr(store, "delivery", reload)
    if "release" in fault:
        monkeypatch.setattr(store, "release", fail_release)
    if fault == "rollback":
        assert submit(env)["error_code"] == "IntegrityError"
    elif fault == "release":
        with pytest.raises(sqlite3.OperationalError, match="release"):
            submit(env)
    elif fault == "lease":
        with pytest.raises(StageBlocked) as error:
            submit(env)
        assert error.value.code == "LeaseLost"
    else:
        with pytest.raises(StateReconciliationError):
            submit(env)
    assert seen[:2] == ["save", "read"]
    assert ("release" in seen) == ("release" in fault)
    assert bool(read(JOB)["initial_repair"].get("reviews")) == (fault != "rollback")


def test_failed_post_author_readback_stops_failure_recording(delivery, monkeypatch):
    workspace = refused_after_review(delivery, monkeypatch, lambda ws: (ws / "late").touch())
    (workspace / "late").unlink()
    store = delivery[1]
    save, read = store.save_delivery, store.delivery
    seen = []

    def lost(job, data, **kwargs):
        clearing = read(job).get("git_timeout", {}).get("operation") == "post-author" and "git_timeout" not in data
        save(job, data, **kwargs)
        if clearing:
            seen.append("clear")
            raise sqlite3.OperationalError("clear")

    def unavailable(job):
        if seen:
            raise sqlite3.OperationalError("read")
        return read(job)

    monkeypatch.setattr(store, "save_delivery", lost)
    monkeypatch.setattr(store, "delivery", unavailable)
    with pytest.raises(StateReconciliationError):
        submit(delivery)
    assert seen == ["clear"] and "git_timeout" not in read(JOB)
