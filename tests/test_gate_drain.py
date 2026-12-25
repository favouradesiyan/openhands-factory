"""The publication gate's own Git, and the recovery it needs around a settled draft (#26).

Faults are injected into real local Git and SQLite, with fake agents and SCM. No live helper runs here.
"""
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.scm import git
from test_autofix import autofix  # noqa: F401
from test_autofix_recovery import reopen, legacy_proof
from test_autofix_repaired_commit import prepared
from test_delivery import delivery, enable, submit  # noqa: F401
from test_feedback import finding, repair, restart
from test_git_drain import DRAIN, JOB, expire  # noqa: F401
from test_source_check import PLATFORM, aborted, enrol
from test_watchdog_status import handoff  # noqa: F401

ROLES = ["planner", "plan_reviewer", "implementer", "diff_reviewer"]
REPAIR = ["implementer", "diff_reviewer"]
# Position: (already published, gate number in that submission, agents that still have to run).
POSITIONS = {
    "final-review": (False, 1, []), "before-intent": (False, 2, []), "push": (False, 3, []),
    "draft": (False, 4, []), "tests-status": (False, 5, []), "review-status": (False, 6, []),
    "feedback-entry": (True, 1, ["diff_reviewer", *REPAIR]), "after-verifier": (True, 4, REPAIR),
}
POSITION = pytest.mark.parametrize("position", POSITIONS)
COMMITTED = pytest.mark.parametrize("committed", [False, True], ids=["rollback", "lost-ack"])


def evidence(env):
    """Every retained record, through a connection the coordinator never used."""
    db = sqlite3.connect(f"file:{env[0].state_db}?mode=ro", uri=True)
    try:
        tables = {table: sorted(map(repr, db.execute(f"SELECT * FROM {table}")))
                  for table in ("jobs", "stages", "attempts", "stage_baselines", "stage_events")}
        tables["runs"] = sorted(row[0] for row in db.execute("SELECT job_id FROM runs"))
        saved, = db.execute("SELECT data FROM deliveries WHERE job_id=?", (JOB,)).fetchone()
        return tables, json.loads(saved)
    finally:
        db.close()


def writes(env):
    scm = env[2]
    return scm.pushes, scm.creates, scm.updates, list(scm.status_calls)


def history(data):
    """What neither an interruption, a refusal nor its drain may change."""
    keys = ("feedback_receipts", "feedback_pending", "repairs", "repair", "repair_limit", "publication_intent",
            "watchdog_statuses", "checks", "reviewed_sha", "base_sha", "draft_number", "initial_repair")
    data = json.loads(json.dumps({key: data.get(key) for key in keys}))
    (data["initial_repair"] or {}).pop("drain_required", None)
    return data


def arrive(env, position):
    """Bring the delivery to the submission that contains this gate."""
    published, number, turns = POSITIONS[position]
    if published:
        assert submit(env)["status"] == "published"
        env[2].findings = [finding(env)]
        repair(env)
    return number, turns


def at_gate(patch, number, act):
    """Call ``act`` once, instead of the first Git command of this gate. It uses no new API."""
    gate, run, state = Delivery._gate, subprocess.run, {"count": 0, "armed": False}

    def counted(self, *args, **kwargs):
        state["count"] += 1
        state["armed"] = state["count"] == number
        try:
            return gate(self, *args, **kwargs)
        finally:
            state["armed"] = False

    def watched(command, *args, **kwargs):
        if state["armed"]:
            state["armed"] = False
            act()
        return run(command, *args, **kwargs)
    patch.setattr(Delivery, "_gate", counted)
    patch.setattr(subprocess, "run", watched)


def interrupt():
    raise KeyboardInterrupt


def crash(env, monkeypatch, number):
    with monkeypatch.context() as patch:
        at_gate(patch, number, interrupt)
        with pytest.raises(KeyboardInterrupt):
            submit(env)
    return evidence(env)


def drain(env):
    """Attest only a saved item, so that a source without one goes on to show its next action."""
    if evidence(env)[1].get("git_timeout"):
        reconcile_delivery(env)


def finish(env, calls, turns, position):
    """One continuation, then nothing further to do."""
    result = submit(env)
    assert result["status"] == "published" and not result["error_code"], result
    assert env[3].calls == calls + turns
    repaired = POSITIONS[position][0]
    assert writes(env)[:3] == ((2, 1, 1) if repaired else (1, 1, 0))
    assert len(result.get("repairs", [])) == repaired
    posts = [(call[0], call[1], call[2]) for call in env[2].status_calls]
    assert len(posts) == len(set(posts)), "an acknowledged status was posted again"
    assert [p[1:] for p in posts if p[0] == result["reviewed_sha"]] == [
        ("software-factory/tests", "success"), ("software-factory/review", "success")]
    before = writes(env)
    env[2].findings = []
    assert submit(env)["status"] == "published"
    assert writes(env) == before and env[3].calls == calls + turns
    return result


# --- An interruption in every gate. ---

@POSITION
def test_interrupted_gate_needs_one_drain_then_continues_once(handoff, monkeypatch, position):  # noqa: F811
    number, turns = arrive(handoff, position)
    tables, saved = crash(handoff, monkeypatch, number)
    calls, written = list(handoff[3].calls), writes(handoff)
    env = restart(handoff)
    refused = submit(env)
    assert refused["error_code"] == DRAIN, "the next owner passed an interrupted gate without a drain"
    marker = saved["git_timeout"]
    assert marker["operation"] == "delivery-gate" and marker["pending"] is True
    env[-1].tick("demo", env[2])
    assert env[3].calls == calls and writes(env) == written
    now = evidence(env)
    assert now[0] == tables and history(now[1]) == history(saved) and now[1]["git_timeout"] == marker

    reconcile_delivery(env)
    now = evidence(env)
    assert now[0] == tables and history(now[1]) == history(saved)
    result = finish(env, calls, turns, position)
    assert result["recoveries"][-1]["git_timeout"] == marker and "git_timeout" not in result
    assert set(tables["attempts"]) <= set(evidence(env)[0]["attempts"]), "an earlier attempt changed"


@PLATFORM
@pytest.mark.parametrize("number", [1, 4], ids=["final-review", "draft"])
def test_enrolled_delivery_keeps_its_budget_and_platform_evidence(delivery, monkeypatch, platform, number):  # noqa: F811
    env = enrol(delivery, platform)
    enable(env)
    tables, saved = crash(env, monkeypatch, number)
    env = restart(env)
    assert submit(env)["error_code"] == DRAIN and env[3].calls == ROLES
    assert history(evidence(env)[1]) == history(saved)
    drain(env)
    result = submit(env)
    assert result["status"] == "published", result
    assert env[3].calls == ROLES and (env[2].pushes, env[2].creates, env[2].updates) == (1, 1, 0)
    assert history(result)["initial_repair"] == history(saved)["initial_repair"]
    assert result.get("checkout_source") == saved.get("checkout_source")
    assert evidence(env)[0]["attempts"] == tables["attempts"]


def test_no_marker_spans_a_provider_write(handoff):  # noqa: F811
    env, seen = handoff, []
    scm = env[2]
    for name in ("push", "publish", "publish_status"):
        def observed(*args, _call=getattr(scm, name), **kwargs):
            seen.append("git_timeout" in evidence(env)[1])
            return _call(*args, **kwargs)
        setattr(scm, name, observed)
    arrive(env, "feedback-entry")
    assert submit(env)["status"] == "published"
    assert len(seen) == 9 and not any(seen)  # Two pushes, two drafts and five statuses.


# --- Saves of the marker itself. ---

class Fault:
    """Break one window's opening or clearing save and record what follows it."""

    def __init__(self, env, monkeypatch, number, when, act, operation="delivery-gate"):
        self.env, self.run = env, subprocess.run
        self.opened, self.fired, self.later, self.git = 0, False, [], []
        store = env[1]
        self.save = save = store.save_delivery

        def saving(job, data, **kwargs):
            if self.fired:
                self.later.append(job)
                return save(job, data, **kwargs)
            marked = (data.get("git_timeout") or {}).get("operation") == operation
            self.opened += marked
            if self.opened == number and marked == (when == "opening"):
                self.before, self.fired = evidence(env), True
                return act(self, lambda: save(job, data, **kwargs))
            return save(job, data, **kwargs)

        def watched(command, *args, **kwargs):
            if self.fired:
                self.git.append(command)
            return self.run(command, *args, **kwargs)
        monkeypatch.setattr(store, "save_delivery", saving)
        monkeypatch.setattr(subprocess, "run", watched)


def rollback(fault, save):
    return aborted(fault.env[1], "deliveries", save, "PRIVATE")


def lost(fault, save):
    save()
    raise sqlite3.OperationalError("PRIVATE")


@COMMITTED
@POSITION
def test_unconfirmed_opening_runs_no_git_and_writes_nothing_else(handoff, monkeypatch, position, committed):  # noqa: F811
    number, turns = arrive(handoff, position)
    with monkeypatch.context() as patch:
        fault = Fault(handoff, patch, number, "opening", lost if committed else rollback)
        with pytest.raises(StateReconciliationError, match="cannot confirm delivery-gate marker") as error:
            submit(handoff)
    assert "PRIVATE" not in str(error.value) and fault.git == fault.later == []
    calls, now = list(handoff[3].calls), evidence(handoff)
    assert now[0] == fault.before[0] and history(now[1]) == history(fault.before[1])
    env = restart(handoff)
    if committed:
        assert now[1]["git_timeout"]["pending"]
        assert submit(env)["error_code"] == DRAIN and env[3].calls == calls
        reconcile_delivery(env)
    else:
        assert now[1] == fault.before[1]
    finish(env, calls, turns, position)


@pytest.mark.parametrize("refused", [True, False], ids=["refusal", "clean"])
@pytest.mark.parametrize("outcome", ["rollback", "committed", "unreadable", "lease-lost"])
@pytest.mark.parametrize("position", ["final-review", "push", "feedback-entry"])
def test_failed_clearing_follows_the_durable_record(handoff, monkeypatch, position, outcome, refused):  # noqa: F811
    env = handoff
    number, turns = arrive(env, position)
    stray = []

    def dirty():
        stray.append(Path(evidence(env)[1]["workspace"]) / "stray.txt")
        stray[0].write_text("x")

    with monkeypatch.context() as patch:
        def act(fault, save):
            if outcome == "rollback":
                return rollback(fault, save)
            if outcome == "committed":
                return lost(fault, save)
            if outcome == "unreadable":
                def unreadable(job):
                    raise sqlite3.OperationalError("PRIVATE")
                patch.setattr(env[1], "delivery", unreadable)
            else:
                with sqlite3.connect(env[0].state_db) as db:
                    db.execute("UPDATE leases SET owner='successor'")
            raise sqlite3.OperationalError("PRIVATE")
        fault = Fault(env, patch, number, "clearing", act)
        if refused:
            at_gate(patch, number, dirty)
        if outcome == "rollback":
            failed = submit(env)
            assert failed["error_code"] == ("DirtyWorkspace" if refused else "IntegrityError"), failed
            assert "IntegrityError" in failed["error"] and "PRIVATE" not in failed["error"]
            assert ("workspace must be clean" in failed["error"]) == refused
        else:
            expected = StageBlocked if outcome == "lease-lost" else StateReconciliationError
            with pytest.raises(expected) as error:
                submit(env)
            if outcome == "lease-lost":
                assert error.value.code == "LeaseLost"
            else:
                assert ("DirtyWorkspace" in str(error.value)) == refused and "PRIVATE" not in str(error.value)
            assert fault.later == [], "an unconfirmed clear was followed by another write"
    calls, now = list(env[3].calls), evidence(env)
    assert now[0] == fault.before[0] and history(now[1]) == history(fault.before[1])
    marked = outcome != "committed"  # A committed clear leaves no marker, and none is claimed.
    assert ("git_timeout" in now[1]) == marked
    if outcome == "lease-lost":
        with sqlite3.connect(env[0].state_db) as db:
            db.execute("DELETE FROM leases")
            db.execute("DELETE FROM capacity")
    env = restart(env)
    if marked:
        assert now[1]["git_timeout"] == fault.before[1]["git_timeout"]
        assert submit(env)["error_code"] == DRAIN and env[3].calls == calls
    elif refused and position == "feedback-entry":  # The refusal returns by itself, without a drain.
        again = submit(env)
        assert again["error_code"] == "DirtyWorkspace" and "git_timeout" not in again and env[3].calls == calls
    if marked:
        reconcile_delivery(env)
    if refused:
        head = git(stray[0].parent, "rev-parse", "HEAD")
        assert submit(env)["error_code"] == "DirtyWorkspace" and env[3].calls == calls
        assert git(stray[0].parent, "rev-parse", "HEAD") == head and stray[0].read_text() == "x"
        stray[0].unlink()
    finish(env, calls, turns, position)


@pytest.mark.parametrize("change", ["type", "owner"])
def test_conflicting_record_or_owner_stops_before_git(handoff, monkeypatch, change):  # noqa: F811
    env, check, seen = handoff, Delivery._check_saved, []

    def conflicted(self, data, lease, purpose):
        with sqlite3.connect(env[0].state_db) as db:
            if change == "type":  # Python equality accepts 1 in place of True.
                saved = self.store.delivery(JOB)
                saved["fixture"], data["fixture"] = 1, True
                db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(saved), JOB))
        if change == "type":
            seen.append(evidence(env))
            return check(self, data, lease, purpose)
        check(self, data, lease, purpose)
        with sqlite3.connect(env[0].state_db) as db:
            db.execute("UPDATE leases SET owner='successor'")
        seen.append(evidence(env))
    monkeypatch.setattr(Delivery, "_check_saved", conflicted)
    with pytest.raises(StateReconciliationError if change == "type" else StageBlocked) as error:
        submit(env)
    assert change == "type" or error.value.code == "LeaseLost"
    assert evidence(env) == seen[0] and len(seen) == 1 and writes(env) == (0, 0, 0, [])


@pytest.mark.parametrize("kind", ["refusal", "timeout", "signal"])
def test_returned_refusal_clears_but_killed_git_keeps_its_marker(handoff, monkeypatch, expire, kind):  # noqa: F811
    env, opened, save = handoff, [], handoff[1].save_delivery

    def record(job, data, **kwargs):
        if (data.get("git_timeout") or {}).get("operation") == "delivery-gate":
            opened.append(dict(data["git_timeout"]))
        return save(job, data, **kwargs)
    monkeypatch.setattr(env[1], "save_delivery", record)
    env[3].hooks["diff_reviewer"] = {
        "refusal": lambda ws: (ws / "stray.txt").write_text("x"),
        "timeout": lambda ws: expire("status"), "signal": lambda ws: expire("status", code=-9)}[kind]
    failed = submit(env)
    assert failed["error_code"] == {
        "refusal": "DirtyWorkspace", "timeout": "GitTimeout", "signal": "GitFailed"}[kind]
    marker = evidence(env)[1].get("git_timeout")
    if kind == "refusal":
        assert marker is None
    elif kind == "signal":
        assert marker == opened[0]
    else:
        assert marker["operation"] == "status" and marker["run_id"] != opened[0]["run_id"]
        assert "pending" not in marker and "superseded" not in marker


# --- A settled draft continues; it is never published again. ---

def test_transient_error_on_a_settled_draft_never_updates_it_again(handoff, monkeypatch):  # noqa: F811
    env = handoff
    submit(env)
    written = writes(env)

    def unavailable(*args):
        raise StageBlocked("provider unavailable", "SCMFailed")
    with monkeypatch.context() as patch:
        patch.setattr(env[2], "feedback", unavailable)
        assert submit(env)["error_code"] == "SCMFailed"
    result = submit(restart(env))
    assert result["status"] == "published" and not result["error_code"]
    assert writes(env) == written and env[3].calls == ROLES


def test_exhausted_budget_survives_a_drain(handoff, expire):  # noqa: F811
    """The drain clears the saved code; the recorded verifier must exhaust the same budget again."""
    env = handoff
    env[0].projects["demo"].feedback.max_repairs = 0
    arrive(env, "after-verifier")
    assert submit(env)["error_code"] == "RepairBudgetExhausted"
    before, calls, written = evidence(env), list(env[3].calls), writes(env)
    expire("--show-toplevel", code=-9)
    assert submit(env)["error_code"] == "GitFailed"
    reconcile_delivery(env)
    env = restart(env)
    assert submit(env)["error_code"] == "RepairBudgetExhausted"
    assert env[3].calls == calls and writes(env) == written
    now = evidence(env)
    assert now[0]["attempts"] == before[0]["attempts"] and history(now[1]) == history(before[1])


@pytest.mark.parametrize("missing", ["review", "number", "review-no-checks", "review-empty-checks",
                                     "review-failed-checks", "sha"])
def test_incomplete_settled_record_runs_no_agent(handoff, monkeypatch, missing):  # noqa: F811
    env = handoff
    crash(env, monkeypatch, 6)
    drain(env)
    if missing.startswith("review"):
        with env[1].db:
            env[1].db.execute("UPDATE stages SET status='pending',output=NULL,evidence_id=NULL"
                              " WHERE job_id=? AND stage='diff_reviewer'", (JOB,))
        if missing != "review":
            saved = env[1].delivery(JOB)
            if missing == "review-no-checks":
                saved.pop("checks")
            else:
                saved["checks"] = {} if missing == "review-empty-checks" else {"status": "failed"}
            env[1].save_delivery(JOB, saved)
    else:
        saved = env[1].delivery(JOB)
        del saved["reviewed_sha" if missing == "sha" else "draft_number"]
        env[1].save_delivery(JOB, saved)
    written = writes(env)
    for _ in range(2):
        env = restart(env)
        assert submit(env)["error_code"] == "PublicationBlocked"
        assert env[3].calls == ROLES and writes(env) == written


CHILD = "UPDATE stages SET {} WHERE job_id LIKE '%:feedback:%'"


@pytest.mark.parametrize("change", ["child", "incomplete", "input_sha", "evidence_id", "model", "contributor",
                                    "attempt", "receipt", "attempt-number", "known-contributor", "attempt-sha",
                                    "attempt-model", "attempt-detail", "completion-event", "event-model", "output", "receipt-evidence", "receipt-rewind", "receipt-pointer", "finding-body", "child-task", "child-job", "double-rewind", "finish-only"])
def test_recorded_verifier_is_never_replaced(handoff, monkeypatch, change):  # noqa: F811
    """Missing evidence refuses. It must not start another verifier to manufacture a replacement."""
    env = handoff
    number, _ = arrive(env, "after-verifier")
    if change == "output":
        env[3].replies["diff_reviewer"] = "VERDICT: REJECT"
    crash(env, monkeypatch, number)
    drain(env)
    with env[1].db:
        for statement in {
            "child": ["DELETE FROM stages WHERE job_id LIKE '%:feedback:%'",
                      "DELETE FROM jobs WHERE job_id LIKE '%:feedback:%'"],
            "output": [CHILD.format("output='VERDICT: APPROVE'")],
            "incomplete": [CHILD.format("status='pending'")], "input_sha": [CHILD.format("input_sha='other'")],
            "evidence_id": [CHILD.format("evidence_id='other'")], "model": [CHILD.format("model='other'")],
            "contributor": [CHILD.format("models='[null]'")],
            "known-contributor": [CHILD.format("models='[\"different-reviewer\"]'")],
            "attempt-number": [CHILD.format("attempts=attempts+1")],
            "attempt-sha": [], "attempt-model": [], "attempt-detail": [],
            "completion-event": ["DELETE FROM stage_events WHERE job_id LIKE '%:feedback:%' AND event='finished'"],
            "event-model": ["UPDATE stage_events SET data=json_set(data,'$.model','other')"
                            " WHERE job_id LIKE '%:feedback:%' AND event='finished'"],
            "attempt": ["DELETE FROM attempts WHERE job_id LIKE '%:feedback:%'"], "receipt": [], "receipt-evidence": [], "receipt-rewind": [], "receipt-pointer": [], "finding-body": [],
            "double-rewind": [CHILD.format("status='pending', attempts=0, output=NULL, evidence_id=NULL")],
            "finish-only": [CHILD.format("status='pending', attempts=0, output=NULL, evidence_id=NULL"),
                            "DELETE FROM attempts WHERE job_id LIKE '%:feedback:%'"],
            "child-task": ["UPDATE jobs SET task='{}' WHERE job_id LIKE '%:feedback:%'"],
            "child-job": ["DELETE FROM jobs WHERE job_id LIKE '%:feedback:%'"],
        }[change]:
            env[1].db.execute(statement)
    if change.startswith("attempt-") and change != "attempt-number":
        with env[1].db:
            row = env[1].db.execute("SELECT rowid,detail FROM attempts WHERE job_id LIKE '%:feedback:%'"
                                   " AND outcome='completed'").fetchone()
            detail = json.loads(row["detail"])
            if change == "attempt-detail":
                detail = []
            else:
                detail["input_sha" if change == "attempt-sha" else "model"] = "different"
            env[1].db.execute("UPDATE attempts SET detail=? WHERE rowid=?", (json.dumps(detail), row["rowid"]))
    if change in ("receipt", "receipt-evidence", "receipt-rewind", "receipt-pointer", "finding-body", "double-rewind", "finish-only"):
        saved = env[1].delivery(JOB)
        receipt = saved["feedback_receipts"][saved["feedback_pending"]]
        if change == "receipt":
            receipt["status"] = "ignored"
        elif change in ("receipt-rewind", "receipt-pointer", "double-rewind", "finish-only"):
            if change == "receipt-pointer":
                saved.pop("feedback_pending")
            for field in ("evidence_id", "model", "verification"):
                receipt.pop(field)
        elif change == "finding-body":
            receipt["finding"]["body"] = "different repair instructions"
        else:
            del receipt["evidence_id"]
        env[1].save_delivery(JOB, saved)
    before, calls, written = evidence(env), list(env[3].calls), writes(env)
    env = restart(env)
    assert submit(env)["error_code"] == "FeedbackConflict"
    now = evidence(env)
    assert env[3].calls == calls and writes(env) == written
    assert now[0] == before[0] and history(now[1]) == history(before[1])


@pytest.mark.parametrize("fault", ["unreadable", "owner-read"])
@COMMITTED
def test_unreadable_repair_admission_writes_nothing(handoff, monkeypatch, fault, committed):  # noqa: F811
    from oh_factory.lease import Lease
    env = handoff
    arrive(env, "after-verifier")
    store, seen = env[1], []
    admit = store.start_repair

    def broken(*args):
        raise sqlite3.OperationalError("PRIVATE")
    with monkeypatch.context() as patch:
        def failing(*args, **kwargs):
            if committed:
                admit(*args, **kwargs)
            seen.append(evidence(env))
            patch.setattr(*((store, "delivery") if fault == "unreadable" else (Lease, "check")), broken)
            raise sqlite3.OperationalError("PRIVATE")
        patch.setattr(store, "start_repair", failing)
        with pytest.raises(StateReconciliationError, match="cannot reconcile repair admission"):
            submit(env)
    assert evidence(env) == seen[0] and bool(seen[0][1].get("repair")) == committed
    calls = list(env[3].calls)
    finish(restart(env), calls, REPAIR, "after-verifier")


@pytest.mark.parametrize("position", ["feedback-entry", "after-verifier"])
def test_dry_run_settles_a_reconciled_draft(handoff, monkeypatch, position):  # noqa: F811
    env = handoff
    number, turns = arrive(env, position)
    crash(env, monkeypatch, number)
    drain(env)
    calls, written = list(env[3].calls), writes(env)
    env[0].projects["demo"].publication = "dry-run"
    env = restart(env)
    result = submit(env)
    assert result["status"] == ("published" if position == "feedback-entry" else "feedback"), result
    assert not result["error_code"] and not result["error"] and result["feedback_preview"]
    assert env[3].calls == calls and writes(env) == written
    env[0].projects["demo"].publication = "enabled"
    finish(restart(env), calls, turns, position)


# --- Published Autofix keeps its saved base. ---

def published_autofix(fixture, monkeypatch, *, repairing=False):
    """An interrupted feedback gate, reconciled, after ``main`` advanced."""
    factory, _, number = prepared(fixture)
    scm, base = fixture[2], fixture[4]
    result = factory.c.submit("demo", number)
    assert result["status"] == "published", result
    with monkeypatch.context() as patch:
        at_gate(patch, 1, interrupt)
        with pytest.raises(KeyboardInterrupt):
            factory.c.submit("demo", number)
    if factory.store.delivery(result["job_id"]).get("git_timeout"):
        reconcile_delivery((None, None, scm, factory.c), result["job_id"])
    (base / "README").write_text("Base advanced\n")
    git(base, "commit", "-am", "docs: advance base")
    return factory, number, result


@pytest.mark.parametrize("identity", ["valid", "missing", "wrong", "boolean", "repair"])
def test_moved_base_with_a_missing_url_needs_the_recorded_draft(autofix, monkeypatch, identity):  # noqa: F811
    factory, number, result = published_autofix(autofix, monkeypatch)
    scm, agents, job = autofix[2], autofix[3], result["job_id"]
    saved = factory.store.delivery(job)
    del saved["draft_url"]
    if identity == "missing":
        del saved["draft_number"]
    elif identity == "wrong":
        saved["draft_number"] += 1
    elif identity == "boolean":
        saved["draft_number"] = True
    elif identity == "repair":
        saved["repair"] = {"from_sha": saved["reviewed_sha"]}
    factory.store.save_delivery(job, saved)
    calls, written = list(agents.calls), (scm.pushes, scm.creates, scm.updates)
    factory = reopen(autofix)[0]
    if identity in ("valid", "wrong"):
        now = factory.c.submit("demo", number)
        assert now["error_code"] == (None if identity == "valid" else "DraftMismatch"), now
        if identity == "valid":
            assert now["status"] == "published" and now["draft_url"] == result["draft_url"]
            assert now["base_sha"] == result["base_sha"]
    else:  # Without a settled identity, the stale-source rule is unchanged.
        with pytest.raises(StageBlocked) as error:
            factory.c.submit("demo", number)
        assert error.value.code == "StaleVerification"
    assert agents.calls == calls and (scm.pushes, scm.creates, scm.updates) == written


def test_dependency_recheck_keeps_the_saved_base(autofix, monkeypatch):  # noqa: F811
    factory, number, result = published_autofix(autofix, monkeypatch)
    scm, agents = autofix[2], autofix[3]
    factory.p.feedback.review_bots = {"qodo[bot]": 42}
    scm.findings = [finding((None, None, scm))]
    monkeypatch.setattr("oh_factory.dependencies.dependency_numbers", lambda body: [42])
    monkeypatch.setattr(scm, "completed_dependency", lambda number: True, raising=False)
    agents.replies["diff_reviewer"] = "VERDICT: REJECT"
    calls = len(agents.calls)
    now = reopen(autofix)[0].c.submit("demo", number)
    assert now["status"] == "published" and not now["error_code"], now
    assert [r["status"] for r in now["feedback_receipts"].values()] == ["ignored"]
    assert agents.calls[calls:] == ["diff_reviewer"] and now["base_sha"] == result["base_sha"]


@pytest.mark.parametrize("code", ["FindingConflict", "LeaseLost"])
def test_opening_stage_refusal_does_not_record_an_unconfirmed_outcome(handoff, monkeypatch, code):
    def refuse(fault, save):
        raise StageBlocked("PRIVATE", code)
    fault = Fault(handoff, monkeypatch, 1, "opening", refuse)
    with pytest.raises(StageBlocked if code == "LeaseLost" else StateReconciliationError) as error:
        submit(handoff)
    if code == "LeaseLost":
        assert error.value.code == code
    else:
        assert "PRIVATE" not in str(error.value)
    assert fault.git == fault.later == []
    assert evidence(handoff) == fault.before


def test_clear_read_preserves_explicit_lease_loss(handoff, monkeypatch):
    def fail_clear(fault, save):
        def lost_owner(job):
            raise StageBlocked("ownership changed", "LeaseLost")
        monkeypatch.setattr(handoff[1], "delivery", lost_owner)
        raise sqlite3.OperationalError("PRIVATE")
    fault = Fault(handoff, monkeypatch, 1, "clearing", fail_clear)
    with pytest.raises(StageBlocked) as error:
        submit(handoff)
    assert error.value.code == "LeaseLost" and fault.later == []
    assert evidence(handoff) == fault.before


def test_clear_read_does_not_promote_auth_recovery(handoff, monkeypatch):
    def fail_clear(fault, save):
        # These records compare equal only under the source-check admission exception.
        saved = handoff[1].delivery(JOB)
        saved.update(error_code="SCMAuthRequired", auth_recovery=False)
        with handoff[1].db:
            handoff[1].db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(saved), JOB))
        raise sqlite3.OperationalError("PRIVATE")
    original = Delivery._failed_gate_clear
    def reconcile(self, data, lease, failure, refusal):
        data.update(error_code="SCMAuthRequired", auth_recovery=True)
        return original(self, data, lease, failure, refusal)
    monkeypatch.setattr(Delivery, "_failed_gate_clear", reconcile)
    fault = Fault(handoff, monkeypatch, 1, "clearing", fail_clear)
    with pytest.raises(StateReconciliationError):
        submit(handoff)
    assert fault.later == []
    assert handoff[1].delivery(JOB)["auth_recovery"] is False


@pytest.mark.parametrize("marked", [False, True])
def test_tick_missing_reviewed_sha_reports_refusal(handoff, monkeypatch, marked):
    env = handoff
    assert submit(env)["status"] == "published"
    env[0].projects["demo"].watchdog_statuses = False
    if marked:
        crash(env, monkeypatch, 1)
    data = env[1].delivery(JOB)
    del data["reviewed_sha"]
    env[1].save_delivery(JOB, data)
    calls, written = list(env[3].calls), writes(env)
    result = env[-1].tick("demo", env[2])
    assert result["error_code"] == (DRAIN if marked else "PublicationBlocked")
    assert env[3].calls == calls and writes(env) == written


@pytest.mark.parametrize("command", ["submit", "tick"])
def test_legacy_autofix_gate_marker_prevents_intake_git(autofix, monkeypatch, command):
    factory, discovered, number = prepared(autofix)
    result = factory.c.submit("demo", number)
    assert result["status"] == "published"
    with monkeypatch.context() as patch:
        at_gate(patch, 1, interrupt)
        with pytest.raises(KeyboardInterrupt):
            factory.c.submit("demo", number)
    legacy_proof(factory, discovered["fingerprint"])
    factory.p.watchdog_statuses = True
    before = factory.store.delivery(result["job_id"])
    calls, scm = list(autofix[3].calls), autofix[2]
    writes_before = scm.pushes, scm.creates
    workspace, run = Path(before["workspace"]), subprocess.run
    def watch(args, *rest, **kwargs):
        if args[0] == "git" and Path(kwargs.get("cwd") or ".") == workspace:
            pytest.fail(f"successor ran checkout Git: {args}")
        return run(args, *rest, **kwargs)
    monkeypatch.setattr(subprocess, "run", watch)
    with pytest.raises(StageBlocked) as error:
        if command == "submit":
            factory.c.submit("demo", number)
        else:
            factory.c.tick("demo", scm)
    assert error.value.code == DRAIN
    assert factory.store.delivery(result["job_id"]) == before
    assert autofix[3].calls == calls and (scm.pushes, scm.creates) == writes_before


@pytest.mark.parametrize("watchdog", [False, True])
@pytest.mark.parametrize("corrupt", [None, "exit", "boolean", "missing-result", "command", "sha", "timeout"])
def test_failed_published_replay_retries_without_republication(autofix, monkeypatch, watchdog, corrupt):
    factory, finding, number = prepared(autofix)
    _, sandbox, scm, agents, _ = autofix
    factory.p.watchdog_statuses = watchdog
    scm.status_calls = []
    scm.publish_status = lambda *args: scm.status_calls.append(args) or len(scm.status_calls)
    first = factory.c.submit("demo", number)
    assert first["status"] == "published"
    legacy_proof(factory, finding["fingerprint"])
    assert factory.discover()["attempts"] == 1
    calls = list(agents.calls), list(sandbox.calls)
    writes_before = scm.pushes, scm.creates, scm.updates
    rows = factory.store.stages(first["job_id"])
    original = sandbox.reproduce
    def fail(self, *args, **kwargs):
        return {**original(self, *args, **kwargs), "stdout": "wrong replay result\n"}
    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "reproduce", fail)
        failed = factory.c.submit("demo", number)
        assert failed["error_code"] == "CheckFailed"
        assert failed["checks"]["status"] == "failed"
        assert failed["checks"]["autofix_replay"]["status"] == "failed"
        if watchdog:
            assert scm.status_calls[-1][1:3] == ("software-factory/review", "pending")
        assert (scm.pushes, scm.creates, scm.updates) == writes_before
    if corrupt:
        saved = factory.store.delivery(first["job_id"])
        checks = saved["checks"]
        if corrupt in ("exit", "boolean"):
            checks["results"][0]["exit_code"] = 1 if corrupt == "exit" else False
        elif corrupt == "missing-result":
            checks["results"] = []
        elif corrupt == "command":
            checks["results"][0]["command"] = "different command"
        elif corrupt == "sha":
            checks["autofix_replay"]["input"]["sha"] = "different SHA"
        else:
            checks["timed_out"] = True
        factory.store.save_delivery(first["job_id"], saved)
    else:
        # A second replay can fail differently; neither failure may strand this same-SHA retry.
        def unavailable(*args, **kwargs):
            if watchdog:
                raise StageBlocked("fixture unavailable", "IsolationUnavailable")
            raise KeyboardInterrupt
        with monkeypatch.context() as patch:
            patch.setattr(sandbox, "reproduce", unavailable)
            if watchdog:
                assert factory.c.submit("demo", number)["error_code"] == "IsolationUnavailable"
            else:
                with pytest.raises(KeyboardInterrupt):
                    factory.c.submit("demo", number)
    probes = len(sandbox.probes)
    factory = reopen(autofix)[0]
    result = factory.c.submit("demo", number)
    if corrupt:
        assert result["error_code"] == (DRAIN if corrupt == "timeout" else "PublicationBlocked"), result
        assert len(sandbox.probes) == probes and factory.store.stages(first["job_id"]) == rows
        assert (list(agents.calls), list(sandbox.calls)) == calls
        assert (scm.pushes, scm.creates, scm.updates) == writes_before
        return
    assert result["status"] == "published" and not result["error_code"], result
    assert len(sandbox.probes) > probes
    assert result["checks"]["status"] == result["checks"]["autofix_replay"]["status"] == "passed"
    assert result["reviewed_sha"] == first["reviewed_sha"]
    assert factory.store.stages(first["job_id"]) == rows
    assert (list(agents.calls), list(sandbox.calls)) == calls
    assert (scm.pushes, scm.creates, scm.updates) == writes_before
    if watchdog:
        assert scm.status_calls[-1][1:3] == ("software-factory/review", "success")


@pytest.mark.parametrize("position", [3, 6], ids=["push", "watchdog"])
@pytest.mark.parametrize("corrupt", ["missing", "empty", "extra", "command", "failed", "boolean"])
def test_settled_command_results_required_before_watchdog_success(handoff, monkeypatch, corrupt, position):
    env = handoff
    env[0].projects["demo"].checks = ["true"]
    crash(env, monkeypatch, position)
    drain(env)
    saved = env[1].delivery(JOB)
    checks = saved["checks"]
    assert checks["commands"] == ["true"] and len(checks["results"]) == 1
    if corrupt == "missing":
        del checks["results"]
    elif corrupt == "empty":
        checks["results"] = []
    elif corrupt == "extra":
        checks["results"] *= 2
    elif corrupt == "command":
        checks["results"][0]["command"] = "another command"
    else:
        checks["results"][0]["exit_code"] = False if corrupt == "boolean" else 1
    env[1].save_delivery(JOB, saved)
    before, calls, written = evidence(env), list(env[3].calls), writes(env)
    for _ in range(2):
        env = restart(env)
        assert submit(env)["error_code"] == "PublicationBlocked"
        assert env[3].calls == calls and writes(env) == written
        now = evidence(env)
        assert now[0] == before[0] and history(now[1]) == history(before[1])


@pytest.mark.parametrize("change", ["evidence_id", "model", "models", "attempt-sha", "event-model"])
def test_publication_review_requires_completed_provenance(handoff, monkeypatch, change):
    env = handoff
    crash(env, monkeypatch, 6)
    drain(env)
    with env[1].db:
        if change in ("evidence_id", "model", "models"):
            value = '["different-model"]' if change == "models" else "different"
            env[1].db.execute(f"UPDATE stages SET {change}=? WHERE job_id=? AND stage='diff_reviewer'", (value, JOB))
        elif change == "attempt-sha":
            env[1].db.execute("UPDATE attempts SET detail=json_set(detail,'$.input_sha','different')"
                              " WHERE job_id=? AND stage='diff_reviewer' AND outcome='completed'", (JOB,))
        else:
            env[1].db.execute("UPDATE stage_events SET data=json_set(data,'$.model','different')"
                              " WHERE job_id=? AND stage='diff_reviewer' AND event='finished'", (JOB,))
    calls, written = list(env[3].calls), writes(env)
    for _ in range(2):
        env = restart(env)
        assert submit(env)["error_code"] == "PublicationBlocked"
        assert env[3].calls == calls and writes(env) == written


@pytest.mark.parametrize('rollback', [False, True])
def test_feedback_completion_and_receipt_are_atomic(handoff, monkeypatch, rollback):
    env = handoff
    arrive(env, 'after-verifier')
    store = env[1]
    original = store.complete
    def complete(job, stage, output, detail, **kwargs):
        if ':feedback:' not in job:
            return original(job, stage, output, detail, **kwargs)
        if rollback:
            before = evidence(env)
            with pytest.raises(sqlite3.IntegrityError):
                aborted(store, 'deliveries', lambda: original(job, stage, output, detail, **kwargs), 'fixture')
            assert evidence(env) == before
        else:
            original(job, stage, output, detail, **kwargs)
        raise KeyboardInterrupt
    monkeypatch.setattr(store, 'complete', complete)
    with pytest.raises(KeyboardInterrupt):
        submit(env)
    saved = store.delivery(JOB)
    receipt = saved['feedback_receipts'][saved['feedback_pending']]
    row, = store.stages(f"{JOB}:feedback:{saved['feedback_pending']}")
    if rollback:
        assert row.status == 'running' and not row.evidence_id
        assert not any(k in receipt for k in ('evidence_id', 'model', 'verification'))
    else:
        assert row.status == 'completed'
        assert receipt['evidence_id'] == row.evidence_id
        assert receipt['model'] == row.model and receipt['verification'] == row.output


def test_unselected_old_finding_does_not_block_repaired_handoff(handoff):
    from dataclasses import asdict
    env = handoff
    arrive(env, "feedback-entry")
    extra = finding(env, id="unselected")
    saved = env[1].delivery(JOB)
    saved.setdefault("feedback_receipts", {})[extra.key] = {"finding": asdict(extra), "status": "verifying"}
    env[1].save_delivery(JOB, saved)
    result = submit(env)
    assert result["status"] == "published" and not result["error_code"], result
    assert result["feedback_receipts"][extra.key] == {"finding": asdict(extra), "status": "obsolete"}
    assert env[2].status_calls[-1][1:3] == ("software-factory/review", "success")


@pytest.mark.parametrize("boundary", ["complete", "readback", "finish", "reload"])
def test_handled_feedback_completion_failure_keeps_checkpoint(handoff, monkeypatch, boundary):
    env = handoff
    arrive(env, "after-verifier")
    store, armed = env[1], {"readback": False, "reload": False}
    complete, stages, finish_run, delivery = store.complete, store.stages, store.finish_run, store.delivery
    with monkeypatch.context() as patch:
        def completed(job, *args, **kwargs):
            result = complete(job, *args, **kwargs)
            if ":feedback:" in job:
                if boundary == "complete":
                    raise sqlite3.OperationalError("fixture acknowledgement lost")
                if boundary == "readback":
                    armed["readback"] = True
            return result
        def read_stages(job):
            if armed["readback"] and ":feedback:" in job:
                armed["readback"] = False
                raise sqlite3.OperationalError("fixture readback failed")
            return stages(job)
        def finished(job, *args, **kwargs):
            if ":feedback:" in job and boundary in ("finish", "reload"):
                armed["reload"] = boundary == "reload"
                raise sqlite3.OperationalError("fixture run acknowledgement lost")
            return finish_run(job, *args, **kwargs)
        def read_delivery(job):
            if armed["reload"]:
                raise sqlite3.OperationalError("fixture reload failed")
            return delivery(job)
        patch.setattr(store, "complete", completed)
        patch.setattr(store, "stages", read_stages)
        patch.setattr(store, "finish_run", finished)
        patch.setattr(store, "delivery", read_delivery)
        if boundary == "finish":
            assert submit(env)["error_code"] == "OperationalError"
        else:
            with pytest.raises(StateReconciliationError):
                submit(env)
    saved = evidence(env)[1]
    receipt = saved["feedback_receipts"][saved["feedback_pending"]]
    row, = stages(f"{JOB}:feedback:{saved['feedback_pending']}")
    assert row.status == "completed" and receipt["evidence_id"] == row.evidence_id
    assert receipt["verification"] == row.output and receipt["model"] == row.model
    calls = list(env[3].calls)
    result = submit(restart(env))
    assert result["status"] == "published" and not result["error_code"], result
    assert env[3].calls == calls + REPAIR
    assert len(result["repairs"]) == 1 and writes(env)[:3] == (2, 1, 1)


def test_completion_uncertainty_bypasses_later_ownership_failure(handoff, monkeypatch):
    from oh_factory.lease import Lease
    env = handoff
    arrive(env, 'after-verifier')
    complete, check = env[1].complete, Lease.check
    armed = {'read': False}
    with monkeypatch.context() as patch:
        def completed(job, *args, **kwargs):
            result = complete(job, *args, **kwargs)
            if ':feedback:' in job:
                armed['read'] = True
                raise sqlite3.OperationalError('lost completion acknowledgement')
            return result
        def checked(self):
            if armed['read']:
                armed['read'] = False
                raise sqlite3.OperationalError('ownership read unavailable')
            return check(self)
        patch.setattr(env[1], 'complete', completed)
        patch.setattr(Lease, 'check', checked)
        with pytest.raises(StateReconciliationError, match='completion'):
            submit(env)
    assert armed['read'], 'an uncertain completion must bypass further ownership reads'
    saved = env[1].delivery(JOB)
    receipt = saved['feedback_receipts'][saved['feedback_pending']]
    row, = env[1].stages(f"{JOB}:feedback:{saved['feedback_pending']}")
    assert row.status == 'completed' and row.evidence_id == receipt['evidence_id']
    calls = list(env[3].calls)
    result = submit(restart(env))
    assert result['status'] == 'published' and not result['error_code'], result
    assert env[3].calls == calls + REPAIR


def test_feedback_admission_ownership_read_failure_preserves_verifier(handoff, monkeypatch):
    import inspect
    from oh_factory.lease import Lease
    env = handoff
    arrive(env, "after-verifier")
    checked = Lease.check
    failed = []
    with monkeypatch.context() as patch:
        def check(self):
            caller = inspect.currentframe().f_back
            if caller.f_code is Delivery._feedback.__code__ and "proposed" in caller.f_locals and not failed:
                failed.append(True)
                raise sqlite3.OperationalError("repair admission ownership read failed")
            return checked(self)
        patch.setattr(Lease, "check", check)
        assert submit(env)["error_code"] == "OperationalError"
    assert failed
    saved = env[1].delivery(JOB)
    receipt = saved["feedback_receipts"][saved["feedback_pending"]]
    assert receipt["status"] == "verifying" and not saved.get("repair")
    assert not saved.get("repairs")
    row, = env[1].stages(f"{JOB}:feedback:{saved['feedback_pending']}")
    assert row.status == "completed" and receipt["evidence_id"] == row.evidence_id
    calls = list(env[3].calls)
    result = submit(restart(env))
    assert result["status"] == "published" and not result["error_code"], result
    assert env[3].calls == calls + REPAIR and len(result["repairs"]) == 1
    assert writes(env)[:3] == (2, 1, 1)


def test_cached_feedback_read_failure_preserves_completed_child(handoff, monkeypatch):
    env = handoff
    arrive(env, "after-verifier")
    crash(env, monkeypatch, 4)
    drain(env)
    env = restart(env)
    store, coordinator = env[1], env[-1]
    stages, execute = store.stages, coordinator._execute_stage
    armed, failed = [], []
    before = evidence(env)
    with monkeypatch.context() as patch:
        def executing(project, job, *args, **kwargs):
            if ":feedback:" in job:
                armed.append(True)
            return execute(project, job, *args, **kwargs)
        def read(job):
            if armed and ":feedback:" in job and not failed:
                failed.append(True)
                raise sqlite3.OperationalError("cached verifier read failed")
            return stages(job)
        patch.setattr(coordinator, "_execute_stage", executing)
        patch.setattr(store, "stages", read)
        try:
            submit(env)
        except StateReconciliationError:
            pass
    assert failed
    after = evidence(env)
    assert after[0]["stages"] == before[0]["stages"]
    assert after[0]["attempts"] == before[0]["attempts"]
    assert after[1]["feedback_receipts"] == before[1]["feedback_receipts"]
    calls = list(env[3].calls)
    result = submit(restart(env))
    assert result["status"] == "published" and not result["error_code"], result
    assert env[3].calls == calls + REPAIR and len(result["repairs"]) == 1


@pytest.mark.parametrize("enrolled", [False, True])
def test_cached_publication_read_failure_preserves_completed_review(handoff, monkeypatch, enrolled):
    env = enrol(handoff) if enrolled else handoff
    crash(env, monkeypatch, 1)
    drain(env)
    env = restart(env)
    store, coordinator = env[1], env[-1]
    stages, execute = store.stages, coordinator._execute_stage
    armed, failed = [], []
    before = evidence(env)
    with monkeypatch.context() as patch:
        def executing(project, job, stage, *args, **kwargs):
            if job == JOB and stage == "diff_reviewer":
                armed.append(True)
            return execute(project, job, stage, *args, **kwargs)
        def read(job):
            if armed and job == JOB and not failed:
                failed.append(True)
                raise sqlite3.OperationalError("cached publication review read failed")
            return stages(job)
        patch.setattr(coordinator, "_execute_stage", executing)
        patch.setattr(store, "stages", read)
        try:
            submit(env)
        except StateReconciliationError:
            pass
    assert failed
    after = evidence(env)
    assert after[0]["stages"] == before[0]["stages"]
    assert after[0]["attempts"] == before[0]["attempts"]
    calls = list(env[3].calls)
    result = submit(restart(env))
    assert result["status"] == "published" and not result["error_code"], result
    assert env[3].calls == calls and writes(env)[:3] == (1, 1, 0)


@pytest.mark.parametrize("change", ["verdict", "legacy-proof"])
def test_publication_verdict_matches_completed_output(handoff, monkeypatch, change):
    env = handoff
    if change == "verdict":
        env[3].replies["diff_reviewer"] = "VERDICT: REJECT"
        assert submit(env)["error_code"] == "ReviewRejected"
        with env[1].db:
            env[1].db.execute("UPDATE stages SET output='VERDICT: APPROVE' WHERE job_id=? AND stage='diff_reviewer'", (JOB,))
    else:
        crash(env, monkeypatch, 1)
        drain(env)
        with env[1].db:
            env[1].db.execute("UPDATE attempts SET detail=json_remove(detail,'$.output_sha256') WHERE job_id=? AND stage='diff_reviewer' AND outcome='completed'", (JOB,))
    before, calls, written = evidence(env), list(env[3].calls), writes(env)
    for _ in range(2):
        env = restart(env)
        assert submit(env)["error_code"] == "PublicationBlocked"
        assert env[3].calls == calls and writes(env) == written
        assert evidence(env)[0] == before[0]


def test_resumed_repair_refuses_changed_confirmed_finding(handoff, monkeypatch):
    env = handoff
    arrive(env, "after-verifier")
    admit = env[1].start_repair
    with monkeypatch.context() as patch:
        def admitted(*args, **kwargs):
            admit(*args, **kwargs)
            raise KeyboardInterrupt
        patch.setattr(env[1], "start_repair", admitted)
        with pytest.raises(KeyboardInterrupt):
            submit(env)
    saved = env[1].delivery(JOB)
    key = saved["repair"]["receipt"]
    saved["feedback_receipts"][key]["finding"]["body"] = "Different finding restored from another record"
    env[1].save_delivery(JOB, saved)
    before, calls, written = evidence(env), list(env[3].calls), writes(env)
    for _ in range(2):
        env = restart(env)
        assert submit(env)["error_code"] == "FeedbackConflict"
        assert env[3].calls == calls and writes(env) == written
        assert evidence(env)[0] == before[0]
        now = history(evidence(env)[1])
        expected = history(before[1])
        expected["repairs"][-1].update(status="blocked", error_code="FeedbackConflict",
                                      error="admitted repair evidence is missing or changed; restore it before retrying")
        assert now == expected


@pytest.mark.parametrize("stage", ["plan_reviewer", "diff_reviewer"])
@pytest.mark.parametrize("change", ["legacy-rejection", "altered-verdict"])
def test_enrolled_verdict_proof_precedes_repair_admission(handoff, monkeypatch, change, stage):
    env = enrol(handoff)
    if change == "legacy-rejection":
        env[3].replies[stage] = "VERDICT: REJECT"
    record = Delivery._record_initial_review
    with monkeypatch.context() as patch:
        def interrupted(self, job, number, data, lease, review):
            if review.stage == stage:
                raise KeyboardInterrupt
            return record(self, job, number, data, lease, review)
        patch.setattr(Delivery, "_record_initial_review", interrupted)
        with pytest.raises(KeyboardInterrupt):
            submit(env)
    with env[1].db:
        if change == "legacy-rejection":
            env[1].db.execute("UPDATE attempts SET detail=json_remove(detail,'$.output_sha256') WHERE job_id=? AND stage=? AND outcome='completed'", (JOB, stage))
        else:
            env[1].db.execute("UPDATE stages SET output='VERDICT: REJECT' WHERE job_id=? AND stage=?", (JOB, stage))
    before, calls, written = evidence(env), list(env[3].calls), writes(env)
    result = submit(restart(env))
    assert result["error_code"] == "PublicationBlocked", result
    assert env[3].calls == calls and writes(env) == written
    assert evidence(env)[0] == before[0]
    assert history(evidence(env)[1]) == history(before[1])


def test_unselected_finding_survives_replacement_push_gate_retry(handoff, monkeypatch):
    env = handoff
    arrive(env, "feedback-entry")
    from dataclasses import asdict
    extra = finding(env, id="unselected")
    saved = env[1].delivery(JOB)
    saved.setdefault("feedback_receipts", {})[extra.key] = {"finding": asdict(extra), "status": "verifying"}
    env[1].save_delivery(JOB, saved)
    crash(env, monkeypatch, 7)
    saved = env[1].delivery(JOB)
    assert saved["repair"]["from_sha"] != saved["reviewed_sha"]
    assert saved["publication_intent"] and saved["feedback_receipts"][extra.key]["status"] == "verifying"
    drain(env)
    calls = list(env[3].calls)
    result = submit(restart(env))
    assert result["status"] == "published" and not result["error_code"], result
    assert env[3].calls == calls
    assert result["feedback_receipts"][extra.key]["status"] == "obsolete"
    assert len(result["repairs"]) == 1 and writes(env)[:3] == (2, 1, 1)
