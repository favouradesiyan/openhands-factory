"""Saved-record fences around the ordinary source check, and what an inspection marker may settle (#26).

Faults are injected into real local Git and SQLite, with fake agents and SCM. No live helper runs here.
"""
import json
import sqlite3
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.lease import Lease
from oh_factory.scm import GitTimeout
from test_delivery import delivery, submit  # noqa: F401
from test_feedback import restart
from test_gate_drain import Fault, evidence, lost, rollback
from test_git_drain import DRAIN, JOB, expire, prepare  # noqa: F401
from test_initial_repair import initial  # noqa: F401
from test_source_check import PLATFORM, ROLES, at_check, durable, enrol, finish, interrupt

OPERATIONS = pytest.mark.parametrize("operation", ["source-check", "delivery-gate"])
REFUSED = pytest.mark.parametrize("refused", [True, False], ids=["refusal", "clean"])


def rewrite(env, change):
    """Another connection saves a newer record. Returns every retained row afterwards."""
    with sqlite3.connect(env[0].state_db) as db:
        data = json.loads(db.execute("SELECT data FROM deliveries WHERE job_id=?", (JOB,)).fetchone()[0])
        change(data)
        db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), JOB))
    return evidence(env)


def dirty(self, data):
    (Path(data["workspace"]) / "stray.txt").write_text("x")


def source_fault(env, patch, when, act):
    """Fault the plan reviewer's check, so one completed planner must survive."""
    return Fault(env, patch, 2, when, act, operation="source-check")


def untouched(env):
    assert env[3].calls == ["planner"] and env[2].pushes == env[2].creates == env[2].updates == 0


# --- A newer record around the window. ---

CHANGES = {
    "evidence": lambda data: data["initial_repair"]["receipts"].append({"round": 1, "stage": "newer"}),
    "budget": lambda data: data["initial_repair"].update(limit=3),
    "dispatch": lambda data: data["initial_repair"].update(dispatch={"stage": "plan_reviewer", "after_attempt": 7}),
    "type": lambda data: data.update(fixture=1),  # Python equality accepts 1 in place of True.
    "auth": lambda data: data.update(auth_recovery=False),  # Admission may promote this; a later save may not.
}


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("when,refused", [("opening", False), ("clearing", False), ("clearing", True)],
                         ids=["opening", "clearing", "clearing-refusal"])
def test_newer_record_around_the_source_window_is_kept(delivery, monkeypatch, when, refused, change):
    env, original, newer = enrol(delivery), Delivery._source_check, []

    def check(self, data, lease):
        if env[3].calls:
            data.update(fixture=True, error_code="SCMAuthRequired", auth_recovery=True)
            self.store.save_delivery(JOB, data, owner=lease.owner)
        return original(self, data, lease)

    def act(fault, save):
        newer.append(rewrite(env, CHANGES[change]))
        return save()
    monkeypatch.setattr(Delivery, "_source_check", check)
    if refused:
        at_check(monkeypatch, 1, dirty)
    fault = source_fault(env, monkeypatch, when, act)
    with pytest.raises(StateReconciliationError) as error:
        submit(env)
    assert ("DirtyWorkspace" in str(error.value)) == refused
    assert evidence(env) == newer[0] and fault.git == fault.later == []
    untouched(env)


@pytest.mark.parametrize("code", ["FindingConflict", "LeaseLost"])
def test_refused_source_opening_records_no_outcome(delivery, monkeypatch, code):
    env = enrol(delivery)

    def refuse(fault, save):
        raise StageBlocked("PRIVATE", code)
    fault = source_fault(env, monkeypatch, "opening", refuse)
    with pytest.raises(StageBlocked if code == "LeaseLost" else StateReconciliationError) as error:
        submit(env)
    if code == "LeaseLost":
        assert error.value.code == code
    else:
        assert str(error.value) == "cannot confirm source-check marker"
    assert evidence(env) == fault.before and fault.git == fault.later == []
    untouched(env)


@pytest.mark.parametrize("cause", ["refusal", "failed-clear", "timeout"])
def test_newer_record_before_the_failure_save_is_kept(delivery, monkeypatch, expire, cause):  # noqa: F811
    env, record, newer = enrol(delivery), Delivery._record_failure, []

    def recording(self, *args):
        newer.append(rewrite(env, CHANGES["budget"]))
        return record(self, *args)
    at_check(monkeypatch, 1, dirty if cause != "timeout" else lambda self, data: expire("status"))
    if cause == "failed-clear":
        source_fault(env, monkeypatch, "clearing", rollback)
    monkeypatch.setattr(Delivery, "_record_failure", recording)
    with pytest.raises(StateReconciliationError, match="GitTimeout" if cause == "timeout" else "DirtyWorkspace"):
        submit(env)
    assert evidence(env) == newer[0] and len(newer) == 1
    assert ("git_timeout" in newer[0][1]) == (cause != "refusal")
    untouched(env)


# --- A clear with an unknown outcome. ---

@REFUSED
@pytest.mark.parametrize("outcome", ["rollback", "committed", "unreadable", "missing", "owner-read",
                                     "lease-lost", "lease-lost-at-read"])
def test_failed_source_clear_follows_the_durable_record(delivery, monkeypatch, outcome, refused):
    env = enrol(delivery)

    def act(fault, save):
        if outcome == "rollback":
            return rollback(fault, save)
        if outcome == "committed":
            return lost(fault, save)
        if outcome == "missing":
            with sqlite3.connect(env[0].state_db) as db:
                db.execute("DELETE FROM deliveries")
        elif outcome == "lease-lost":
            with sqlite3.connect(env[0].state_db) as db:
                db.execute("UPDATE leases SET owner='successor'")
        else:
            def broken(*args):
                if outcome == "lease-lost-at-read":
                    raise StageBlocked("ownership changed", "LeaseLost")
                raise sqlite3.OperationalError("PRIVATE")
            patch.setattr(env[1], "owns" if outcome == "owner-read" else "delivery", broken)
        raise sqlite3.OperationalError("PRIVATE")

    with monkeypatch.context() as patch:
        if refused:
            at_check(patch, 1, dirty)
        fault = source_fault(env, patch, "clearing", act)
        if outcome == "rollback":
            failed = submit(env)
            assert failed["error_code"] == ("DirtyWorkspace" if refused else "IntegrityError"), failed
            assert "clearing its drain marker failed (IntegrityError)" in failed["error"]
            assert ("workspace must be clean" in failed["error"]) == refused and "PRIVATE" not in failed["error"]
        elif outcome.startswith("lease-lost"):
            with pytest.raises(StageBlocked) as error:
                submit(env)
            assert error.value.code == "LeaseLost" and fault.later == []
        else:
            with pytest.raises(StateReconciliationError, match="Source check ended with") as error:
                submit(env)
            assert ("DirtyWorkspace" in str(error.value)) == refused and "PRIVATE" not in str(error.value)
            assert fault.later == [], "an unconfirmed clear was followed by another write"
    untouched(env)
    if outcome == "missing":
        with sqlite3.connect(env[0].state_db) as db:
            assert db.execute("SELECT count(*) FROM deliveries").fetchone() == (0,)
        return
    now, marker = evidence(env), fault.before[1]["git_timeout"]
    assert now[0] == fault.before[0] and now[1].get("git_timeout") == (None if outcome == "committed" else marker)
    if outcome not in ("rollback", "committed"):
        assert now == fault.before
    if outcome == "lease-lost":
        env[1].release(JOB, "successor")
    saved, env = durable(env), restart(env)
    if outcome != "committed":
        assert submit(env)["error_code"] == DRAIN
        untouched(env)
        reconcile_delivery(env)
    if refused:
        assert submit(env)["error_code"] == "DirtyWorkspace"
        untouched(env)
        (Path(saved[0]["workspace"]) / "stray.txt").unlink()
    finish(env, saved, ["planner"])


# --- Inspection identity. ---

@OPERATIONS
@pytest.mark.parametrize("code", [None, -9], ids=["timeout", "signal"])
def test_killed_inspection_keeps_its_identity(delivery, monkeypatch, expire, operation, code):  # noqa: F811
    env, opened = enrol(delivery), []

    def kill(*args):
        opened.append(durable(env)[0]["git_timeout"])
        expire("status", code=code)
    if operation == "source-check":
        at_check(monkeypatch, 1, kill)
    else:
        original = Delivery._check_gate
        monkeypatch.setattr(Delivery, "_check_gate", lambda self, *args: kill() or original(self, *args))
    failed = submit(env)
    assert failed["error_code"] == ("GitTimeout" if code is None else "GitFailed"), failed
    marker = durable(env)[0]["git_timeout"]
    assert opened[0]["operation"] == operation and opened[0]["pending"] is opened[0]["inspection"] is True
    if code:
        assert marker == opened[0]
    else:
        assert marker["run_id"] != opened[0]["run_id"]
        assert {k: v for k, v in marker.items() if k not in ("run_id", "at")} == {
            "operation": "status", "inspection": True}
    item, = env[1].interrupted_items(JOB)
    assert item == {"git": True, "run_id": marker["run_id"], "operation": marker["operation"]}


@pytest.mark.parametrize("operation", ["post-author", "stage-baseline", "checkout-install"])
def test_other_windows_are_not_stamped(delivery, operation):
    env = enrol(delivery)
    assert submit(env)["status"] == "dry-run"
    data = env[1].delivery(JOB)
    with leased(env) as lease, Delivery(env[-1], "demo", env[2])._marked_git(data, lease, operation):
        assert "inspection" not in durable(env)[0]["git_timeout"]


# --- Killed Git that escapes the ordinary recorder. ---

def leased(env):
    assert env[1].claim(JOB, "fixture", 60, project="demo", global_limit=9, project_limit=9)
    return Lease(env[1], JOB, "fixture", 60)


def killed(env, marker, **attributes):
    """A saved delivery holding ``marker``, and a timeout in its checkout."""
    assert submit(env)["status"] == "dry-run"
    data = env[1].delivery(JOB)
    data["git_timeout"] = marker
    env[1].save_delivery(JOB, data)
    exc = GitTimeout(data["workspace"], "status", 120)
    for name, value in attributes.items():
        setattr(exc, name, value)
    return exc


def escape(env, exc):
    with leased(env) as lease, Delivery(env[-1], "demo", env[2])._git_timeouts(JOB, lease):
        raise exc


STAMPED = {"run_id": "old", "operation": "source-check", "at": 1, "pending": True, "inspection": True,
           "superseded": [{"run_id": "older", "operation": "diff", "at": 0}]}


@pytest.mark.parametrize("replaces", ["old", "other", None])
def test_only_the_replaced_marker_passes_on_its_identity(delivery, replaces):
    env = enrol(delivery)
    exc = killed(env, json.loads(json.dumps(STAMPED)), **({"replaces": replaces} if replaces else {}))
    before = durable(env)
    with pytest.raises(GitTimeout) as raised:
        escape(env, exc)
    assert raised.value is exc
    now = durable(env)
    marker = now[0].pop("git_timeout")
    assert marker["run_id"] not in ("old", "older") and marker["operation"] == "status" and "pending" not in marker
    if replaces == "old":
        assert marker["inspection"] is True and "superseded" not in marker
    else:  # Another command's timeout proves nothing about this inspection.
        kept = {k: v for k, v in STAMPED.items() if k != "superseded"}
        assert "inspection" not in marker and marker["superseded"] == [*STAMPED["superseded"], kept]
    del before[0]["git_timeout"], before[0]["updated_at"], now[0]["updated_at"]
    assert now == before


@pytest.mark.parametrize("fault", ["expected", "before-save", "rollback", "lost-ack", "unreadable", "missing",
                                   "owner-read", "lease-lost", "lease-lost-at-save"])
def test_escaped_timeout_saves_only_over_the_confirmed_record(delivery, monkeypatch, fault):
    env, store = enrol(delivery), delivery[1]
    exc = killed(env, json.loads(json.dumps(STAMPED)), replaces="old")
    if fault in ("expected", "missing"):
        exc.expected = store.delivery(JOB)
    before, save, saves = evidence(env), store.save_delivery, []

    def saving(job, data, **kwargs):
        saves.append(job)
        if fault == "before-save":
            newer.append(rewrite(env, CHANGES["budget"]))
        elif fault == "rollback":
            return rollback(probe, lambda: save(job, data, **kwargs))
        elif fault == "lost-ack":
            return lost(probe, lambda: save(job, data, **kwargs))
        elif fault == "lease-lost-at-save":
            raise StageBlocked("ownership changed", "LeaseLost")
        return save(job, data, **kwargs)

    def broken(*args):
        raise sqlite3.OperationalError("PRIVATE")
    newer, probe = [], type("Probe", (), {"env": env})
    if fault == "expected":
        newer.append(rewrite(env, CHANGES["budget"]))
    with monkeypatch.context() as patch:
        patch.setattr(store, "save_delivery", saving)
        if fault == "unreadable":
            patch.setattr(store, "delivery", broken)
        elif fault == "missing":
            patch.setattr(store, "delivery", lambda job: None)
        elif fault == "owner-read":
            patch.setattr(store, "owns", broken)
        elif fault == "lease-lost":
            patch.setattr(store, "owns", lambda *args: False)
        with pytest.raises(StageBlocked if fault.startswith("lease") else StateReconciliationError) as raised:
            escape(env, exc)
    if fault.startswith("lease"):
        assert raised.value.code == "LeaseLost"
    else:
        assert "GitTimeout: git status timed out" in str(raised.value) and "PRIVATE" not in str(raised.value)
    assert len(saves) == (fault in ("before-save", "rollback", "lost-ack", "lease-lost-at-save"))
    now = evidence(env)
    if fault == "lost-ack":
        assert now[1]["git_timeout"]["operation"] == "status" and now[1]["git_timeout"]["inspection"] is True
        assert now[0] == before[0]
    else:
        assert now == (newer or [before])[0]
    assert store.interrupted_items(JOB), "the next owner would not be gated"


def test_first_submission_has_no_record_to_mark(delivery):
    env = enrol(delivery)
    exc = GitTimeout("/nonexistent", "status", 120)
    with pytest.raises(GitTimeout) as raised:
        escape(env, exc)
    assert raised.value is exc and env[1].delivery(JOB) is None


# --- An inspection never proves that an author finished. ---

@pytest.mark.parametrize("marker,settled", [
    ({"operation": "source-check", "pending": True, "inspection": True}, False),
    ({"operation": "delivery-gate", "pending": True, "inspection": True}, False),
    ({"operation": "status", "inspection": True}, False),
    ({"operation": "source-check", "pending": True}, False),
    ({"operation": "delivery-gate", "pending": True}, False),
    ({"operation": "post-author", "pending": True}, True),
    ({"operation": "status"}, True),
], ids=["source", "gate", "replacement", "historical-source", "historical-gate", "post-author", "unstamped-timeout"])
def test_attested_inspection_keeps_a_finished_author_dispatch(delivery, monkeypatch, marker, settled):
    prepare(delivery, "enrolled")
    store, complete = delivery[1], delivery[1].complete

    def stop(job, stage, *args, **kwargs):
        complete(job, stage, *args, **kwargs)
        if stage == "implementer":
            raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(store, "complete", stop)
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
    data = store.delivery(JOB)
    dispatch = data["initial_repair"]["dispatch"]
    assert dispatch == {"stage": "implementer", "after_attempt": 0}
    marker = data["git_timeout"] = {"run_id": "fixture", "at": 1, **marker}
    store.save_delivery(JOB, data)
    before, env = durable(delivery), restart(delivery)
    assert submit(env)["error_code"] == DRAIN and env[3].calls == ROLES[:3]
    reconcile_delivery(env)
    now = durable(env)
    assert now[0]["recovery"]["git_timeout"] == marker and "git_timeout" not in now[0]
    assert now[1:] == before[1:] and env[1].interrupted_items(JOB) == []
    assert now[0]["initial_repair"].get("dispatch") == (None if settled else dispatch)
    for key in ("receipts", "limit"):
        assert now[0]["initial_repair"][key] == before[0]["initial_repair"][key]
    result = submit(env)
    if settled:
        assert result["status"] == "dry-run" and env[3].calls == ROLES, result
    else:
        assert result["error_code"] == DRAIN and env[3].calls == ROLES[:3], result
        assert durable(env)[0]["initial_repair"]["dispatch"] == dispatch


# --- Repair ledger. ---

@PLATFORM
@pytest.mark.parametrize("cut", ["crash", "timeout"])
@pytest.mark.parametrize("rounds,exhausted", [(0, False), (3, False), (5, False), (5, True)],
                         ids=["0", "3", "5", "5-exhausted"])
def test_interrupted_source_check_spends_no_repair(initial, monkeypatch, expire, platform, cut,  # noqa: F811
                                                   rounds, exhausted):
    env = enrol(initial[0], platform)
    agents, original = env[3], Delivery._source_check

    def review(workspace):
        count = agents.calls.count("plan_reviewer")
        rejected = count <= rounds or exhausted
        agents.replies["plan_reviewer"] = f"finding-{count}\nVERDICT: REJECT" if rejected else "VERDICT: APPROVE"
    agents.hooks["plan_reviewer"] = review

    def check(self, data, lease):
        # The last planned round's review is next.
        if agents.calls.count("planner") == rounds + 1:
            assert len(data["initial_repair"]["receipts"]) == rounds
            with monkeypatch.context() as patch:
                at_check(patch, 0, interrupt if cut == "crash" else lambda self, data: expire("status"))
                return original(self, data, lease)
        return original(self, data, lease)
    with monkeypatch.context() as patch:
        patch.setattr(Delivery, "_source_check", check)
        if cut == "crash":
            with pytest.raises(KeyboardInterrupt):
                submit(env)
        else:
            assert submit(env)["error_code"] == "GitTimeout"
    before, calls = durable(env), list(agents.calls)
    ledger = before[0]["initial_repair"]["receipts"]
    assert len(ledger) == rounds and before[0]["initial_repair"]["limit"] == 5
    env = restart(env)
    env[-1].executor_factory = initial[2]
    assert submit(env)["error_code"] == DRAIN and agents.calls == calls
    reconcile_delivery(env)
    now = durable(env)
    assert now[1:] == before[1:] and now[0]["initial_repair"]["receipts"] == ledger
    result = submit(env)
    assert result["initial_repair"]["receipts"] == ledger and result["initial_repair"]["limit"] == 5
    if exhausted:
        assert result["error_code"] == "InitialRepairBudgetExhausted" and agents.calls == calls + ["plan_reviewer"]
        assert submit(env)["error_code"] == "InitialRepairBudgetExhausted"
    else:
        assert result["status"] == "dry-run" and agents.calls == calls + ROLES[1:], result
        assert submit(env)["status"] == "dry-run"
    assert agents.calls == calls + (["plan_reviewer"] if exhausted else ROLES[1:])
    assert durable(env)[0]["initial_repair"]["receipts"] == ledger
    assert env[2].pushes == env[2].creates == env[2].updates == 0
