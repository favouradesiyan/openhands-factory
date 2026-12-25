"""Injected-fault probes for the ordinary enrolled check before stage dispatch. No live helper."""
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from test_autofix import autofix, discover_one, ready  # noqa: F401
from test_baseline_drain import crash_after_block, fail_once, prepare_reset
from test_delivery import delivery, submit  # noqa: F401
from test_feedback import finding, publish, repair, restart
from test_git_drain import DRAIN, JOB, expire  # noqa: F401
from test_gitlab import API, verified_checkout

ROLES = ["planner", "plan_reviewer", "implementer", "diff_reviewer"]
PLATFORM = pytest.mark.parametrize("platform", ["github", "gitlab"])
STAGE = pytest.mark.parametrize("n", range(4), ids=ROLES)
COMMITTED = pytest.mark.parametrize("committed", [False, True], ids=["rollback", "lost-ack"])


def enrol(env, platform="github"):
    project, scm = env[0].projects["demo"], env[2]
    project.initial_max_repairs = 5
    if platform == "gitlab":
        project.scm, project.gitlab_api_url = "gitlab", API
        scm.canonical_repo = API + "/projects/42"
        scm.repo_aliases = {project.repo, scm.canonical_repo}
        scm.checkout = verified_checkout(scm, scm.checkout)
    return env


def durable(env):
    """Read through a new connection: delivery, stage evidence and attempts."""
    db = sqlite3.connect(env[0].state_db)
    try:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT data FROM deliveries WHERE job_id=?", (JOB,)).fetchone()
        stages = db.execute("SELECT * FROM stages"
                            " WHERE job_id=? ORDER BY seq", (JOB,)).fetchall()
        return json.loads(row[0]), stages, db.execute("SELECT * FROM attempts ORDER BY rowid").fetchall()
    finally:
        db.close()


def aborted(store, table, call, text):
    """Let SQLite itself roll the write back."""
    store.db.execute(f"CREATE TEMP TRIGGER undo BEFORE UPDATE ON {table} "
                     f"BEGIN SELECT RAISE(ABORT, '{text}'); END")
    try:
        return call()
    finally:
        store.db.execute("DROP TRIGGER undo")


def core(data):
    """Everything but the marker, the clock and failure display."""
    drop = {"git_timeout", "updated_at", "status", "error", "error_code", "interrupted_error", "interrupted_items"}
    data = json.loads(json.dumps({k: v for k, v in data.items() if k not in drop}))
    data.get("initial_repair", {}).pop("drain_required", None)
    return data


def at_check(monkeypatch, n, act):
    """Call ``act`` inside the n-th check that ``run`` makes."""
    original, seen = Delivery._initial_workspace, []

    def check(self, data):
        seen.append(True)
        if len(seen) == n + 1:
            act(self, data)
        return original(self, data)
    monkeypatch.setattr(Delivery, "_initial_workspace", check)


def finish(env, before, calls):
    """One continuation: no completed agent again, same evidence, contributors and budget."""
    result = submit(env)
    assert result["status"] == "dry-run", result
    assert env[3].calls == calls + ROLES[len(calls):] == ROLES
    data, stages, attempts = durable(env)
    assert attempts[:len(before[2])] == before[2]
    assert len(attempts) == len(ROLES)
    done = {r["stage"]: r for r in before[1] if r["status"] == "completed"}
    assert {r["stage"]: r for r in stages if r["stage"] in done} == done
    assert all(r["attempts"] == 1 for r in stages)
    for key in ("receipts", "limit"):
        assert data["initial_repair"][key] == before[0]["initial_repair"][key]
    assert data["reviewed_sha"] == data["checks"]["sha"] == stages[-1]["input_sha"]
    if before[0].get("checks"):
        assert data["checks"] == before[0]["checks"]
    assert "git_timeout" not in data
    return result


def interrupt(self, data):
    raise KeyboardInterrupt


@PLATFORM
@STAGE
def test_coordinator_crash_gates_then_continues_once(delivery, monkeypatch, platform, n):
    env = enrol(delivery, platform)
    at_check(monkeypatch, n, interrupt)
    with pytest.raises(KeyboardInterrupt):
        submit(env)
    calls, saved = list(env[3].calls), durable(env)
    assert calls == ROLES[:n]
    env = restart(env)
    refused = submit(env)
    assert env[3].calls == calls, "the next owner ran an agent without a drain"
    marker = saved[0]["git_timeout"]
    assert refused["error_code"] == DRAIN and marker["operation"] == "source-check" and marker["pending"]
    assert env[-1].tick("demo", env[2]) is None and env[3].calls == calls and env[2].pushes == 0
    assert core({k: v for k, v in refused.items() if k != "job_id"}) == core(saved[0])
    reconcile_delivery(env)
    assert durable(env)[1] == saved[1]
    result = finish(env, saved, calls)
    assert result["recoveries"][-1]["git_timeout"] == marker


@STAGE
@COMMITTED
def test_failed_opening_runs_no_git_and_writes_nothing_else(delivery, monkeypatch, n, committed):
    env, save, run = enrol(delivery), delivery[1].save_delivery, subprocess.run
    opened, previous, git_after, later = [], [], [], []

    def saving(job, data, **kw):
        if opened:
            later.append(True)
        if (data.get("git_timeout") or {}).get("operation") == "source-check":
            previous.append(durable(env))
            if len(previous) == n + 1:
                opened.append(data["git_timeout"]["run_id"])
                if not committed:
                    return aborted(env[1], "deliveries", lambda: save(job, data, **kw), "opening fault")
                save(job, data, **kw)
                raise sqlite3.OperationalError("opening fault")
        return save(job, data, **kw)

    def watched(command, *a, **kw):
        if opened:
            git_after.append(command)
        return run(command, *a, **kw)
    monkeypatch.setattr(env[1], "save_delivery", saving)
    monkeypatch.setattr(subprocess, "run", watched)
    with pytest.raises(StateReconciliationError, match="cannot confirm source-check marker") as err:
        submit(env)
    assert "opening fault" not in str(err.value) and isinstance(err.value.__cause__, sqlite3.Error)
    assert git_after == [] and later == []
    now, calls = durable(env), list(env[3].calls)
    assert now[1:] == previous[-1][1:] and core(now[0]) == core(previous[-1][0]) and calls == ROLES[:n]
    env = restart(env)
    if committed:
        assert now[0]["git_timeout"]["run_id"] == opened[0]
        assert submit(env)["error_code"] == DRAIN and env[3].calls == calls
        reconcile_delivery(env)
    else:
        assert now[0] == previous[-1][0]
    finish(env, now, calls)


@COMMITTED
@pytest.mark.parametrize("recorder", ["saves", "fails"])
@pytest.mark.parametrize("refused", [True, False], ids=["refusal", "clean"])
def test_failed_clearing_keeps_the_refusal(delivery, monkeypatch, committed, recorder, refused):
    """A saved marker keeps gating. A committed clear stays cleared: nothing recreates it or records an outcome."""
    env, save, state, later = enrol(delivery), delivery[1].save_delivery, [], []
    if refused:
        at_check(monkeypatch, 1, lambda self, data: (Path(data["workspace"]) / "stray.txt").write_text("x"))

    def saving(job, data, **kw):
        marker = data.get("git_timeout") or {}
        if "cleared" in state:
            later.append(job)
        if marker.get("operation") == "source-check":
            if not (state and state[-1] == "cleared"):
                state.append(marker["run_id"])
            elif recorder == "fails":
                raise sqlite3.OperationalError("disk I/O error")
        elif len(state) == 2 and "cleared" not in state:
            # The second check's clearing save.
            state.append("cleared")
            if committed:
                save(job, data, **kw)
            raise sqlite3.OperationalError("disk I/O error")
        return save(job, data, **kw)
    # The first window's clear has one marker in ``state``; the second has two.
    monkeypatch.setattr(env[1], "save_delivery", saving)
    if committed or recorder == "fails":
        with pytest.raises(StateReconciliationError) as error:
            submit(env)
        assert ("DirtyWorkspace" in str(error.value)) == refused and "disk I/O" not in str(error.value)
    else:
        failed = submit(env)
        if refused:
            assert failed["error_code"] == "DirtyWorkspace"
            assert "workspace must be clean" in failed["error"] and "OperationalError" in failed["error"]
        else:
            assert failed["error_code"] == "OperationalError"
    saved, calls = durable(env), list(env[3].calls)
    assert calls == ["planner"]
    gated = not committed
    assert bool(saved[0].get("git_timeout")) == gated and len(later) == gated
    monkeypatch.undo()
    env = restart(env)
    workspace = Path(saved[0]["workspace"])
    if gated:
        assert saved[0]["git_timeout"]["run_id"] == state[1]
        assert submit(env)["error_code"] == DRAIN and env[3].calls == calls
        reconcile_delivery(env)
    if refused:  # The refusal returns by itself, without a drain.
        again = submit(env)
        assert again["error_code"] == "DirtyWorkspace" and "git_timeout" not in again and env[3].calls == calls
        (workspace / "stray.txt").unlink()
    finish(env, saved, calls)


@STAGE
def test_ordinary_refusal_needs_no_drain(delivery, monkeypatch, n):
    env = enrol(delivery)
    at_check(monkeypatch, n, lambda self, data: (Path(data["workspace"]) / "stray.txt").write_text("x"))
    failed = submit(env)
    assert failed["error_code"] == "DirtyWorkspace" and "git_timeout" not in durable(env)[0]
    saved, calls = durable(env), list(env[3].calls)
    (Path(failed["workspace"]) / "stray.txt").unlink()
    finish(restart(env), saved, calls)


@pytest.mark.parametrize("when", ["opening", "clearing"])
def test_expired_owner_writes_nothing(delivery, monkeypatch, when):
    env = enrol(delivery)
    snapshots, save = [], env[1].save_delivery

    def expire_owner():
        with sqlite3.connect(env[0].state_db) as db:
            db.execute("UPDATE leases SET owner='successor'")
        snapshots.append(durable(env))

    def saving(job, data, **kw):
        if when == "opening" and data.get("git_timeout") and not snapshots:
            expire_owner()
        return save(job, data, **kw)
    monkeypatch.setattr(env[1], "save_delivery", saving)
    if when == "clearing":
        at_check(monkeypatch, 0, lambda self, data: expire_owner())
    with pytest.raises(StageBlocked, match="ownership lost"):
        submit(env)
    assert durable(env) == snapshots[0] and env[3].calls == []
    assert bool(snapshots[0][0].get("git_timeout")) == (when == "clearing")


def test_conflicting_durable_evidence_is_kept(delivery, monkeypatch):
    """Durable review identity changes after the caller read it; a bare marker save erases that change."""
    env, original, changed = enrol(delivery), Delivery._source_check, []

    def check(self, data, lease):
        if self.store.stages(JOB)[-1].input_sha and not changed:
            saved = self.store.delivery(JOB)
            saved["initial_repair"]["diff_inputs"][data["checks"]["sha"]]["tree_sha"] = "different-tree"
            self.store.save_delivery(JOB, saved, owner=lease.owner)
            changed.append(durable(env))
        return original(self, data, lease)
    monkeypatch.setattr(Delivery, "_source_check", check)
    with pytest.raises(StateReconciliationError):
        submit(env)
    assert durable(env) == changed[0] and env[3].calls == ROLES[:3]
    monkeypatch.undo()
    env = restart(env)
    assert submit(env)["error_code"] == "HeadMismatch" and env[3].calls == ROLES[:3]
    assert "different-tree" in json.dumps(durable(env)[0])


def test_auth_recovery_is_the_only_early_write(delivery, monkeypatch):
    env, fail = enrol(delivery), [True]
    original = Delivery._check_dependency_admission

    def admission(self, issue, data):
        if fail:
            fail.clear()
            raise StageBlocked("fixture login expired", "SCMAuthRequired")
        return original(self, issue, data)
    monkeypatch.setattr(Delivery, "_check_dependency_admission", admission)
    assert submit(env)["error_code"] == "SCMAuthRequired"
    before = durable(env)
    assert "auth_recovery" not in before[0]
    at_check(monkeypatch, 0, interrupt)
    with pytest.raises(KeyboardInterrupt):
        submit(env)
    after = durable(env)
    assert after[0]["auth_recovery"] is True and after[0]["git_timeout"]["operation"] == "source-check"
    assert core(after[0]) == core(before[0]) | {"auth_recovery": True}
    env = restart(env)
    reconcile_delivery(env)
    finish(env, after, [])


def test_other_operation_cannot_settle_a_historical_baseline(delivery, expire, monkeypatch):
    prepare_reset(delivery, "enrolled")
    fail_once(delivery, lambda workspace: expire("reset"))
    crash_after_block(delivery, monkeypatch)
    saved = delivery[1].delivery(JOB)
    saved["initial_repair"]["dispatch"] = {"stage": "implementer", "after_attempt": 0}
    assert saved["git_timeout"]["pending"]
    saved["git_timeout"]["operation"] = "source-check"
    delivery[1].save_delivery(JOB, saved)
    env = restart(delivery)
    reconcile_delivery(env)
    calls = list(env[3].calls)
    assert submit(env)["error_code"] == DRAIN and env[3].calls == calls
    assert durable(env)[0]["initial_repair"]["dispatch"] == {"stage": "implementer", "after_attempt": 0}


@pytest.fixture
def operations(monkeypatch):
    seen, original = [], Delivery._marked_git

    def marked(self, data, lease, operation, **kwargs):
        seen.append(operation)
        return original(self, data, lease, operation, **kwargs)
    monkeypatch.setattr(Delivery, "_marked_git", marked)
    return seen


@pytest.mark.parametrize("excluded", ["zero-budget", "published-feedback"])
def test_other_paths_never_open_the_marker(delivery, operations, excluded):
    if excluded == "zero-budget":
        assert submit(delivery)["status"] == "dry-run"
    else:
        publish(delivery)
        delivery[2].findings = [finding(delivery)]
        repair(delivery)
        assert submit(delivery)["status"] == "published"
    assert "post-author" in operations and "source-check" not in operations


def test_enrolled_autofix_never_opens_the_marker(autofix, operations, monkeypatch):
    factory, scm, agents = autofix[0], autofix[2], autofix[3]
    factory.c.config.projects["demo"].initial_max_repairs = 5
    checks, original = [], Delivery._initial_workspace
    monkeypatch.setattr(Delivery, "_initial_workspace", lambda self, data: checks.append(1) or original(self, data))
    _, number = ready(autofix, discover_one(autofix))
    result = factory.c.submit("demo", number, scm)
    assert result.get("autofix_fingerprint") and result.get("initial_repair"), result
    assert len(checks) >= 4 and "source-check" not in operations, (checks, operations)
