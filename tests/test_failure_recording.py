"""Failure recording under real SQLite faults: what is surfaced, and exactly what is durable. No live helper."""
import sqlite3
import traceback
from dataclasses import replace
from pathlib import Path

import pytest

from oh_factory import cli
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from test_delivery import delivery, submit  # noqa: F401
from test_feedback import restart
from test_git_drain import DRAIN, JOB, expire  # noqa: F401
from conftest import reconcile_delivery
from test_source_check import aborted, at_check, durable, enrol, finish

TABLES = ("deliveries", "runs", "stages", "attempts")
CLEAR = pytest.mark.parametrize("clear", ["rollback", "lost-ack"])
RECORDER = pytest.mark.parametrize("fault", [
    "save-rollback", "save-lost-ack", "finish-rollback", "finish-lost-ack", "owner-read", "lease-lost"])


def tables(env):
    """Every column of every relevant row, through a new connection."""
    db = sqlite3.connect(env[0].state_db)
    try:
        return {t: db.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in TABLES}
    finally:
        db.close()


def run_row(env):
    db = sqlite3.connect(env[0].state_db)
    db.row_factory = sqlite3.Row
    try:
        return dict(db.execute("SELECT * FROM runs WHERE job_id=?", (JOB,)).fetchone())
    finally:
        db.close()


def lose_lease(env):
    with sqlite3.connect(env[0].state_db) as db:
        db.execute("UPDATE leases SET owner='successor'")


def break_recorder(monkeypatch, env, fault):
    """Break the recorder's own writes, not the checks before it. Returns the durable state it started from."""
    store, record, seen = env[1], Delivery._record_failure, {}

    def recording(self, job_id, data, lease, exc):
        seen.update(before=tables(env), run=run_row(env), delivery=durable(env)[0], original=exc,
                    code=getattr(exc, "code", type(exc).__name__), message=str(exc))
        save, done = store.save_delivery, store.finish_run
        with monkeypatch.context() as m:
            if fault == "save-rollback":
                m.setattr(store, "save_delivery", lambda *a, **k: aborted(
                    store, "deliveries", lambda: save(*a, **k), "recorder fault"))
            elif fault == "save-lost-ack":
                def lost(*a, **k):
                    save(*a, **k)
                    raise sqlite3.OperationalError("recorder fault")
                m.setattr(store, "save_delivery", lost)
            elif fault == "finish-rollback":
                m.setattr(store, "finish_run", lambda *a, **k: aborted(
                    store, "runs", lambda: done(*a, **k), "recorder fault"))
            elif fault == "finish-lost-ack":
                def lost(*a, **k):
                    done(*a, **k)
                    raise sqlite3.OperationalError("recorder fault")
                m.setattr(store, "finish_run", lost)
            elif fault == "owner-read":
                def unreadable(*a):
                    raise sqlite3.OperationalError("recorder fault")
                m.setattr(store, "owns", unreadable)
            else:
                lose_lease(env)
            return record(self, job_id, data, lease, exc)
    monkeypatch.setattr(Delivery, "_record_failure", recording)
    return seen


def check_durable(env, seen, fault, code, message):
    """The exact rows a new connection sees after the fault, against those the recorder started from."""
    now, run, data = tables(env), run_row(env), durable(env)[0]
    assert now["stages"] == seen["before"]["stages"] and now["attempts"] == seen["before"]["attempts"]
    if fault in ("save-rollback", "owner-read", "lease-lost"):
        assert now == seen["before"], "nothing was saved, so nothing may look recorded"
        return data
    changed = {k for k in data.keys() | seen["delivery"].keys() if data.get(k) != seen["delivery"].get(k)}
    assert changed <= {"status", "error", "error_code", "interrupted_error", "updated_at", "git_timeout",
                       "interrupted_items"}, changed
    assert (data["status"], data["error_code"], data["error"]) == ("blocked", code, message)
    if fault == "finish-lost-ack":
        assert (run["status"], run["error_code"], run["error"]) == ("blocked", code, message)
    else:  # Not fabricated: the run row is as the recorder found it. block_run may already have blocked it.
        assert {k: v for k, v in run.items() if k != "updated_at"} == {
            k: v for k, v in seen["run"].items() if k != "updated_at"}
    return data


def break_clear(monkeypatch, env, clear):
    """Fault the save that clears the second source-check marker."""
    store, save, ids = env[1], env[1].save_delivery, []

    def saving(job, data, **kw):
        marker = data.get("git_timeout") or {}
        if marker.get("operation") == "source-check":
            if marker["run_id"] not in ids:
                ids.append(marker["run_id"])
        elif len(ids) == 2 and "cleared" not in ids:
            ids.append("cleared")
            if clear == "rollback":
                return aborted(store, "deliveries", lambda: save(job, data, **kw), "clearing fault")
            save(job, data, **kw)
            raise sqlite3.OperationalError("clearing fault")
        return save(job, data, **kw)
    monkeypatch.setattr(store, "save_delivery", saving)
    return ids


def stray(self, data):
    (Path(data["workspace"]) / "stray.txt").write_text("x")


@RECORDER
def test_source_refusal_survives_both_faults(delivery, monkeypatch, fault):
    """Only a clear confirmed as rolled back reaches the recorder; see the next test for a lost reply."""
    env = enrol(delivery)
    at_check(monkeypatch, 1, stray)
    seen = break_recorder(monkeypatch, env, fault)
    ids = break_clear(monkeypatch, env, "rollback")
    with pytest.raises(StageBlocked if fault == "lease-lost" else StateReconciliationError) as raised:
        submit(env)
    exc, shown = raised.value, "".join(traceback.format_exception(raised.value))
    assert "clearing fault" in shown and "workspace must be clean" in shown
    if fault == "lease-lost":
        assert exc.code == "LeaseLost" and exc.__context__ is seen["original"]
    else:
        assert "DirtyWorkspace" in str(exc) and "workspace must be clean" in str(exc)
        assert "clearing its drain marker failed" in str(exc)
        assert "recorder fault" in str(exc.__cause__)
        assert "clearing fault" not in str(exc) and "recorder fault" not in str(exc)
    data = check_durable(env, seen, fault, "DirtyWorkspace", seen["message"])
    assert data["git_timeout"]["run_id"] == ids[1]
    assert env[3].calls == ["planner"]
    saved = durable(env)
    monkeypatch.undo()
    if fault == "lease-lost":
        env[1].release(JOB, "successor")
    env = restart(env)
    assert submit(env)["error_code"] == DRAIN and env[3].calls == ["planner"]
    reconcile_delivery(env)
    again = submit(env)
    assert again["error_code"] == "DirtyWorkspace" and env[3].calls == ["planner"]
    (Path(data["workspace"]) / "stray.txt").unlink()
    finish(env, saved, ["planner"])


@CLEAR
def test_recorded_refusal_keeps_clear_detail_before_any_successor(delivery, monkeypatch, clear):
    env = enrol(delivery)
    at_check(monkeypatch, 1, stray)
    ids = break_clear(monkeypatch, env, clear)
    if clear == "lost-ack":
        seen = break_recorder(monkeypatch, env, None)
        with pytest.raises(StateReconciliationError, match="DirtyWorkspace: workspace must be clean") as raised:
            submit(env)
        assert "clearing its drain marker failed" in str(raised.value) and "clearing fault" not in str(raised.value)
        data, run = durable(env)[0], run_row(env)
        assert seen["original"] is raised.value and tables(env) == seen["before"], "an outcome was saved"
        assert "git_timeout" not in data and data.get("error_code") is run["error_code"] is None
        return
    failed = submit(env)
    data, run = durable(env)[0], run_row(env)
    assert data["error_code"] == run["error_code"] == failed["error_code"] == "DirtyWorkspace"
    assert data["error"] == run["error"] and data["error"].startswith("workspace must be clean")
    assert "clearing its drain marker failed" in data["error"] and "clearing fault" not in data["error"]
    assert data["git_timeout"]["run_id"] == ids[1]


def ordinary(env, kind):
    """Existing failures that never reach source-check. Budget zero, so the delivery is not enrolled."""
    if kind == "checks":
        env[0].projects["demo"].checks = ["false"]
        return StageBlocked, "CheckFailed"
    if kind == "agent":
        def boom(workspace):
            raise RuntimeError("agent broke")
        env[3].hooks["implementer"] = boom
        return RuntimeError, "RuntimeError"
    env[3].replies["plan_reviewer"] = "No.\nVERDICT: REJECT"
    return StageBlocked, "ReviewRejected"


@pytest.mark.parametrize("kind", ["checks", "agent", "review"])
@RECORDER
def test_ordinary_failures_stay_primary(delivery, monkeypatch, kind, fault):
    kinds, code = ordinary(delivery, kind)
    seen = break_recorder(monkeypatch, delivery, fault)
    with pytest.raises(StageBlocked if fault == "lease-lost" else StateReconciliationError) as raised:
        submit(delivery)
    exc = raised.value
    message = "Unexpected delivery failure" if kind == "agent" else seen["message"]
    check_durable(delivery, seen, fault, code, message)
    if fault == "lease-lost":
        assert exc.code == "LeaseLost" and exc.__context__ is seen["original"]
        return
    assert isinstance(exc, StateReconciliationError) and type(seen["original"]) is kinds
    assert code in str(exc) and message in str(exc)
    assert isinstance(exc.__cause__, sqlite3.Error) and "recorder fault" in str(exc.__cause__)


@pytest.mark.parametrize("fault", ["save-rollback", "finish-rollback"])
def test_tick_does_not_pass_over_an_unsaved_refusal(delivery, monkeypatch, fault):
    ordinary(delivery, "checks")
    scm = delivery[2]
    scm.issues[4] = replace(scm.issues[3], number=4, url="https://github.com/owner/repo/issues/4")
    seen = break_recorder(monkeypatch, delivery, fault)
    with pytest.raises(StateReconciliationError) as raised:
        delivery[-1].tick("demo", scm)
    assert "recorder fault" in "".join(traceback.format_exception(raised.value))
    assert delivery[1].delivery("demo:issue-4") is None and seen["code"] == "CheckFailed"


def test_existing_blocked_refusal_still_does_not_stop_tick(delivery):
    ordinary(delivery, "checks")
    scm = delivery[2]
    scm.issues[4] = replace(scm.issues[3], number=4, url="https://github.com/owner/repo/issues/4", labels=())
    assert delivery[-1].tick("demo", scm)["error_code"] == "CheckFailed"
    assert delivery[-1].tick("demo", scm) is None




@pytest.mark.parametrize("fault", [sqlite3.OperationalError, OSError, ValueError])
@pytest.mark.parametrize("command", ["submit", "tick"])
def test_uncertain_record_is_visible_and_stops_other_work(delivery, monkeypatch, capsys, fault, command):
    ordinary(delivery, "checks")
    scm, store = delivery[2], delivery[1]
    scm.issues[4] = replace(scm.issues[3], number=4, url="https://github.com/owner/repo/issues/4")
    original, before = Delivery._record_failure, []

    def recording(self, *args, **kwargs):
        before.append(tables(delivery))
        def failed_save(*args, **kwargs):
            raise fault("uncertain recorder")
        monkeypatch.setattr(store, "save_delivery", failed_save)
        monkeypatch.setattr(store, "release", failed_save)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Delivery, "_record_failure", recording)
    monkeypatch.setattr(cli, "load_config", lambda path: delivery[0])
    monkeypatch.setattr(cli, "StateStore", lambda path: store)
    monkeypatch.setattr(cli, "Coordinator", lambda cfg, state: delivery[-1])
    delivery[-1].scms["demo"] = scm
    args = [command, "-c", "unused", "--project", "demo"]
    if command == "submit":
        args += ["--issue", "3"]
    assert cli.main(args) == 2
    shown = capsys.readouterr().err
    assert all(s in shown for s in ("CheckFailed", "checks failed", fault.__name__, "inspect")), shown
    assert "uncertain recorder" not in shown
    # cli closes the shared store, so reopen only for this inspection.
    with sqlite3.connect(delivery[0].state_db) as db:
        assert db.execute("SELECT data FROM deliveries WHERE job_id='demo:issue-4'").fetchone() is None
        for table in ("deliveries", "runs", "stages", "attempts"):
            assert db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() == before[0][table]


def test_non_sqlite_recorder_failure_stops_polling(delivery, monkeypatch):
    ordinary(delivery, "checks")
    scm, store = delivery[2], delivery[1]
    scm.issues[4] = replace(scm.issues[3], number=4, url="https://github.com/owner/repo/issues/4")
    original = Delivery._record_failure

    def recording(self, *args, **kwargs):
        def failed_save(*args, **kwargs):
            raise OSError("recorder write could not be confirmed")
        with monkeypatch.context() as patch:
            patch.setattr(store, "save_delivery", failed_save)
            return original(self, *args, **kwargs)

    monkeypatch.setattr(Delivery, "_record_failure", recording)
    with pytest.raises(StateReconciliationError, match="CheckFailed"):
        delivery[-1].tick("demo", scm)
    assert store.delivery("demo:issue-4") is None


@pytest.mark.parametrize("code", [None, -9], ids=["timeout", "signal"])
def test_killed_git_and_recorder_rollback_leave_only_opening_marker(delivery, expire, monkeypatch, code):
    env = enrol(delivery)
    at_check(monkeypatch, 1, lambda self, data: expire("status", code=code))
    seen = break_recorder(monkeypatch, env, "save-rollback")
    with pytest.raises(StateReconciliationError, match="GitTimeout" if code is None else "GitFailed"):
        submit(env)
    assert tables(env) == seen["before"]
    marker = seen["delivery"]["git_timeout"]
    assert marker["operation"] == "source-check" and marker["pending"] and "superseded" not in marker
    env = restart(env)
    assert submit(env)["error_code"] == DRAIN and env[3].calls == ["planner"]
    assert durable(env)[0]["git_timeout"] == marker


def test_recorder_association_conflict_remains_authoritative(delivery, monkeypatch):
    ordinary(delivery, "review")
    original, before = Delivery._record_failure, []

    def recording(self, *args):
        before.append(tables(delivery))

        def conflict(*args, **kwargs):
            raise StageBlocked("finding association changed during issue intake", "FindingConflict")
        monkeypatch.setattr(self.store, "save_delivery", conflict)
        return original(self, *args)
    monkeypatch.setattr(Delivery, "_record_failure", recording)
    with pytest.raises(StageBlocked) as raised:
        submit(delivery)
    assert raised.value.code == "FindingConflict"
    assert tables(delivery) == before[0]


@pytest.mark.parametrize("original", [sqlite3.OperationalError, ValueError])
def test_original_persistence_text_stays_out_of_cli(delivery, monkeypatch, capsys, original):
    cfg, store, scm, _, coordinator = delivery

    def fail_phase(*args, **kwargs):
        def fail_save(*args, **kwargs):
            raise OSError("PRIVATE recorder")
        monkeypatch.setattr(store, "save_delivery", fail_save)
        raise original("PRIVATE original")

    monkeypatch.setattr(store, "run_phase", fail_phase)
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    monkeypatch.setattr(cli, "StateStore", lambda path: store)
    monkeypatch.setattr(cli, "Coordinator", lambda cfg, state: coordinator)
    coordinator.scms["demo"] = scm
    assert cli.main(["submit", "-c", "unused", "--project", "demo", "--issue", "3"]) == 2
    shown = capsys.readouterr().err
    assert "PRIVATE" not in shown and original.__name__ in shown and "OSError" in shown
    assert "inspect the durable record" in shown


def test_recorder_lease_loss_survives_failed_release(delivery, monkeypatch):
    def fail_release(*args):
        raise sqlite3.OperationalError("PRIVATE cleanup")

    ordinary(delivery, "review")
    seen = break_recorder(monkeypatch, delivery, "lease-lost")
    monkeypatch.setattr(delivery[1], "release", fail_release)
    with pytest.raises(StageBlocked) as error:
        submit(delivery)
    assert error.value.code == "LeaseLost" and delivery[1].owns(JOB, "successor")
    assert tables(delivery) == seen["before"]
