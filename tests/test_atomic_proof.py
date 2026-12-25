"""A stale writer never replaces a newer durable record, and never spends a repair round on changed proof (#26).

Faults and races are injected into real SQLite and local Git, with fake agents and SCM.
"""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from test_delivery import delivery, enable, submit  # noqa: F401
from test_feedback import finding, publish, repair, restart
from test_gate_drain import at_gate, evidence
from test_git_drain import JOB, expire  # noqa: F401
from test_source_check import PLATFORM, aborted, enrol
from test_writer_handoff import FAILURES, prepare


def change(env, edit):
    """Commit a change to the saved delivery through another connection; return the record it leaves."""
    with sqlite3.connect(env[0].state_db) as db:
        saved = json.loads(db.execute("SELECT data FROM deliveries WHERE job_id=?", (JOB,)).fetchone()[0])
        edit(saved)
        db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(saved), JOB))
    return saved


def newer(saved):
    saved["checks"]["results"].append({"command": "newer evidence", "exit_code": 1})


def successor(env):
    with sqlite3.connect(env[0].state_db) as db:
        db.execute("UPDATE leases SET owner='successor'")


def before_recording(monkeypatch, act):
    record = Delivery._record_failure

    def recording(self, *args):
        act()
        return record(self, *args)
    monkeypatch.setattr(Delivery, "_record_failure", recording)


# --- A terminal enrolled failure settles only its own dispatch. ---

def terminal(env, act=lambda: None, failure=lambda: RuntimeError("PRIVATE")):
    prepare(env, "enrolled")

    def stop(workspace):
        (workspace / "partial.txt").write_text("retained")
        act()
        raise failure()
    env[3].hooks["implementer"] = stop


def unused(kind="transient"):
    failure = FAILURES[kind]()
    failure.stage_metadata = {"model": None, "contributed": False}
    return failure


@pytest.mark.parametrize("dispatch", [{"stage": "implementer", "after_attempt": 97},
                                      {"stage": "implementer", "after_attempt": False}, None])
@pytest.mark.parametrize("failure", [FAILURES["crash"], FAILURES["quota"], unused],
                         ids=["terminal", "quota", "clean-retry"])
def test_failure_keeps_a_changed_dispatch_and_its_stage(delivery, dispatch, failure):
    left = []

    def act():
        change(delivery, lambda saved: saved["initial_repair"].update(dispatch=dispatch))
        left.append(evidence(delivery))
    terminal(delivery, act, failure)
    with pytest.raises(StateReconciliationError):
        submit(delivery)
    now = evidence(delivery)
    assert json.dumps(now, sort_keys=True) == json.dumps(left[0], sort_keys=True)
    assert delivery[3].calls.count("implementer") == 1 and "alternate" not in delivery[3].calls
    assert (Path(now[1]["workspace"]) / "partial.txt").read_text() == "retained"
    assert delivery[1].circuit("implementer") is None


def test_terminal_failure_keeps_other_newer_evidence(delivery):
    terminal(delivery, lambda: change(delivery, lambda saved: saved.update(fixture="newer")))
    failed = submit(delivery)
    saved = evidence(delivery)[1]
    assert failed["error_code"] == "RuntimeError" and saved["fixture"] == "newer"
    assert "dispatch" not in saved["initial_repair"] and saved["initial_repair"]["drain_required"]


@pytest.mark.parametrize("fault", ["rollback", "lost-ack", "read", "lease"])
def test_uncertain_settlement_writes_nothing_more(delivery, monkeypatch, fault):
    env, store = delivery, delivery[1]
    block, read, left = store.block_run, store.delivery, []

    def blocked(*args, **kwargs):
        if fault == "lease":
            successor(env)
        if fault in ("rollback", "lease"):
            left.append(evidence(env))
        if fault == "rollback":
            return aborted(store, "runs", lambda: block(*args, **kwargs), "PRIVATE")
        block(*args, **kwargs)
        left.append(evidence(env))
        if fault == "lost-ack":
            raise sqlite3.OperationalError("PRIVATE")

    def reading(job):
        if left and fault == "read":
            raise sqlite3.OperationalError("PRIVATE")
        return read(job)
    terminal(env)
    monkeypatch.setattr(store, "block_run", blocked)
    monkeypatch.setattr(store, "delivery", reading)
    with pytest.raises(StageBlocked if fault == "lease" else StateReconciliationError) as error:
        submit(env)
    assert "PRIVATE" not in str(error.value)
    assert error.value.code == "LeaseLost" if fault == "lease" else "RuntimeError" in str(error.value)
    assert evidence(env) == left[0]
    # The stage and its dispatch settle together or not at all.
    assert ("dispatch" in left[0][1]["initial_repair"]) == (fault in ("rollback", "lease"))


def test_change_before_recording_a_settled_failure_is_kept(delivery, monkeypatch):
    left = []
    terminal(delivery)
    before_recording(monkeypatch, lambda: left.append(change(
        delivery, lambda saved: saved["initial_repair"].update(dispatch={"stage": "implementer", "after_attempt": 97}))))
    with pytest.raises(StateReconciliationError, match="RuntimeError"):
        submit(delivery)
    assert evidence(delivery)[1] == left[0]


@pytest.mark.parametrize("crashed", [False, True])
def test_unused_dispatch_is_settled_and_retried(delivery, monkeypatch, crashed):
    """A failure that proves no contribution needs no drain, even if the coordinator dies before recording it."""
    prepare(delivery, "enrolled")
    agents = delivery[3]

    def refused(workspace):
        failure = StageBlocked("sign in", "Refused")
        failure.stage_metadata = {"model": None, "contributed": False}
        raise failure
    agents.hooks["implementer"] = refused
    record = Delivery._record_failure
    with monkeypatch.context() as patch:
        def crash(*args):
            raise KeyboardInterrupt
        patch.setattr(Delivery, "_record_failure", crash if crashed else record)
        if crashed:
            with pytest.raises(KeyboardInterrupt):
                submit(delivery)
        else:
            assert submit(delivery)["error_code"] == "Refused"
    policy = evidence(delivery)[1]["initial_repair"]
    assert "dispatch" not in policy and policy["clean_retry"]["stage"] == "implementer"
    agents.hooks.clear()
    assert submit(delivery)["status"] == "dry-run" and agents.calls.count("implementer") == 2


# --- Repair admission proves both approvals before it spends anything. ---

PROOF = {
    "row": "UPDATE stages SET status='pending',output=NULL,evidence_id=NULL WHERE job_id=? AND stage='diff_reviewer'",
    "output": "UPDATE stages SET output='Changed'||char(10)||'VERDICT: APPROVE' WHERE job_id=? AND stage='diff_reviewer'",
    "input": "UPDATE stages SET input_sha='other' WHERE job_id=? AND stage='diff_reviewer'",
    "models": "UPDATE stages SET models='[\"other\"]' WHERE job_id=? AND stage='diff_reviewer'",
    "attempt": "DELETE FROM attempts WHERE job_id=? AND stage='diff_reviewer' AND outcome='completed'",
    "event": "DELETE FROM stage_events WHERE job_id=? AND stage='diff_reviewer' AND event='finished'",
}


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize("proof", PROOF)
@pytest.mark.parametrize("role", ["verifier", "prior"])
def test_changed_proof_spends_no_round_and_restored_proof_spends_one(delivery, monkeypatch, provider, role, proof):
    env = delivery
    cfg, store, scm, agents, _ = env
    cfg.projects["demo"].scm = provider
    scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
    scm.repo_aliases = {cfg.projects["demo"].repo, scm.canonical_repo}
    publish(env)
    scm.findings = [finding(env)]
    repair(env)
    start, seen, kept = store.start_repair, [], {}

    def changed(job, proposed, owner, **kwargs):
        target = f"{job}:feedback:{proposed['repair']['receipt']}" if role == "verifier" else job
        with sqlite3.connect(cfg.state_db) as db:
            for table in ("stages", "attempts", "stage_events"):
                kept[table] = db.execute(f"SELECT * FROM {table}").fetchall()
            db.execute(PROOF[proof], (target,))
        seen.append(evidence(env))
        return start(job, proposed, owner, **kwargs)
    calls = list(agents.calls)
    with monkeypatch.context() as patch:
        patch.setattr(store, "start_repair", changed)
        assert submit(env)["error_code"] == "FeedbackConflict"
    tables, saved = evidence(env)
    assert tables == seen[0][0] and not saved.get("repairs") and not saved.get("repair")
    for key in ("feedback_pending", "feedback_receipts", "checks", "reviewed_sha", "repair_limit"):
        assert saved[key] == seen[0][1][key]
    assert agents.calls == calls + ["diff_reviewer"] and scm.pushes == 1

    with sqlite3.connect(cfg.state_db) as db:
        for table, rows in kept.items():
            db.execute(f"DELETE FROM {table}")
            db.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
    result = submit(restart(env))
    assert result["status"] == "published" and len(result["repairs"]) == 1, result
    assert agents.calls == calls + ["diff_reviewer", "implementer", "diff_reviewer"] and scm.pushes == 2


def test_consistent_replacement_of_the_prior_review_is_not_the_admitted_one(delivery, monkeypatch):
    """Every proof agrees with the new text, but it is not the review that this admission read."""
    from hashlib import sha256
    publish(delivery)
    delivery[2].findings = [finding(delivery)]
    repair(delivery)
    start, text = delivery[1].start_repair, "Another review\nVERDICT: APPROVE"

    def changed(job, proposed, owner, **kwargs):
        with sqlite3.connect(delivery[0].state_db) as db:
            db.execute("UPDATE stages SET output=? WHERE job_id=? AND stage='diff_reviewer'", (text, job))
            db.execute("UPDATE attempts SET detail=json_set(detail,'$.output_sha256',?) WHERE job_id=?"
                       " AND stage='diff_reviewer' AND outcome='completed'", (sha256(text.encode()).hexdigest(), job))
        return start(job, proposed, owner, **kwargs)
    monkeypatch.setattr(delivery[1], "start_repair", changed)
    assert submit(delivery)["error_code"] == "FeedbackConflict"
    assert not evidence(delivery)[1].get("repairs")


def test_change_before_recording_a_refused_admission_is_kept(delivery, monkeypatch):
    publish(delivery)
    delivery[2].findings = [finding(delivery)]
    left = []

    def refused(*args, **kwargs):
        raise StageBlocked("fixture refusal", "FeedbackConflict")
    monkeypatch.setattr(delivery[1], "start_repair", refused)
    before_recording(monkeypatch, lambda: left.append(change(delivery, lambda saved: saved.update(repair_limit=0))))
    with pytest.raises(StateReconciliationError, match="FeedbackConflict: fixture refusal"):
        submit(delivery)
    assert evidence(delivery)[1] == left[0]


def test_lost_lease_at_admission_changes_nothing(delivery, monkeypatch):
    publish(delivery)
    delivery[2].findings = [finding(delivery)]
    start, seen = delivery[1].start_repair, []

    def lost(*args, **kwargs):
        successor(delivery)
        seen.append(evidence(delivery))
        return start(*args, **kwargs)
    monkeypatch.setattr(delivery[1], "start_repair", lost)
    with pytest.raises(StageBlocked) as error:
        submit(delivery)
    assert error.value.code == "LeaseLost" and evidence(delivery) == seen[0]


# --- A publication gate replaces only the record it admitted. ---

GATE = pytest.mark.parametrize("number,written", [(1, (0, 0)), (3, (0, 0)), (4, (1, 0))],
                               ids=["final-review", "push", "draft"])


def published(env):
    return env[2].pushes, env[2].creates


def kept(env, left):
    return json.dumps(evidence(env)[1], sort_keys=True) == json.dumps(left[0], sort_keys=True)


@GATE
@PLATFORM
def test_change_after_the_precheck_stops_before_git(delivery, monkeypatch, platform, number, written):
    env, check, left, count = enrol(delivery, platform), Delivery._check_saved, [], []
    enable(env)

    def raced(self, data, lease, purpose):
        admitted = check(self, data, lease, purpose)
        if purpose == "delivery gate":
            count.append(True)
            if len(count) == number:
                left.append(change(env, newer))
        return admitted
    monkeypatch.setattr(Delivery, "_check_saved", raced)
    monkeypatch.setattr(Delivery, "_check_gate", lambda self, *a, _run=Delivery._check_gate: (
        pytest.fail("gate Git ran on a changed record") if left else _run(self, *a)))
    with pytest.raises(StateReconciliationError, match="saved delivery changed"):
        submit(env)
    assert kept(env, left) and published(env) == written


@GATE
@PLATFORM
@pytest.mark.parametrize("refused", [False, True])
def test_change_during_gate_git_is_kept(delivery, monkeypatch, platform, number, written, refused):
    env, left = enrol(delivery, platform), []
    enable(env)

    def act():
        left.append(change(env, newer))
        if refused:
            (Path(left[0]["workspace"]) / "stray.txt").write_text("x")
    at_gate(monkeypatch, number, act)
    with pytest.raises(StateReconciliationError) as error:
        submit(env)
    assert ("DirtyWorkspace: workspace must be clean" in str(error.value)) == refused
    assert kept(env, left) and left[0]["git_timeout"]["pending"] and published(env) == written


@pytest.mark.parametrize("code", [None, -9], ids=["timeout", "signal"])
def test_killed_gate_git_never_replaces_a_newer_marker(delivery, monkeypatch, expire, code):  # noqa: F811
    env, left = enrol(delivery), []
    enable(env)

    def other(saved):
        saved["git_timeout"]["run_id"] = "another run"
    options = {} if code is None else {"code": code}
    env[3].hooks["diff_reviewer"] = lambda ws: expire(
        "status", stop=lambda: left.append(change(env, other)), **options)
    with pytest.raises(StateReconciliationError, match="GitTimeout" if code is None else "GitFailed"):
        submit(env)
    assert kept(env, left)


@pytest.mark.parametrize("fault", ["none", "rollback"])
def test_change_after_the_clear_and_before_recording_is_kept(delivery, monkeypatch, fault):
    env, store, left = enrol(delivery), delivery[1], []
    enable(env)
    save = store.save_delivery

    def saving(job, data, **kwargs):
        opened = ((store.delivery(job) or {}).get("git_timeout") or {}).get("operation") == "delivery-gate"
        if fault == "rollback" and opened and "git_timeout" not in data:
            return aborted(store, "deliveries", lambda: save(job, data, **kwargs), "PRIVATE")
        return save(job, data, **kwargs)
    env[3].hooks["diff_reviewer"] = lambda ws: (ws / "stray.txt").write_text("x")
    monkeypatch.setattr(store, "save_delivery", saving)
    before_recording(monkeypatch, lambda: left.append(change(env, newer)))
    with pytest.raises(StateReconciliationError, match="DirtyWorkspace: workspace must be clean"):
        submit(env)
    assert kept(env, left) and ("git_timeout" in left[0]) == (fault == "rollback")


def test_guard_cleanup_error_does_not_replace_the_gate_outcome(delivery, monkeypatch):
    env, guards, left = enrol(delivery), delivery[1].write_guards, []
    enable(env)

    @contextmanager
    def failing(*args):
        try:
            with guards(*args):
                yield
        finally:
            if left:
                raise OSError("cannot release guard")
    monkeypatch.setattr(env[1], "write_guards", failing)
    at_gate(monkeypatch, 3, lambda: left.append(change(env, newer)))
    with pytest.raises(StateReconciliationError):
        submit(env)
    assert kept(env, left) and published(env) == (0, 0)
