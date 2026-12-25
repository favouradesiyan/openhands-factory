"""Publication, author completion and feedback never replace a newer delivery (#26).

Changes are committed through another SQLite connection, with real local Git and fake agents and SCM.
"""
import json
import sqlite3
from dataclasses import replace

import pytest

from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.scm import git
from test_atomic_proof import before_recording, change, kept, published
from test_delivery import delivery, enable, submit  # noqa: F401
from test_feedback import finding, interrupted_repair, publish, repair, restart
from test_gate_drain import evidence, writes
from test_git_drain import JOB
from test_source_check import enrol
from test_watchdog_status import handoff  # noqa: F401
from test_writer_handoff import replaceable


def fail_checks(saved):
    saved["checks"]["status"] = "failed"


def lower(saved):
    saved["repair_limit"] = 0


def once(left, env, edit):
    """Commit ``edit`` the first time this is called."""
    def act(*_):
        if not left:
            left.append(change(env, edit))
    return act


# --- 1. Publication uses only the checks that were reviewed. ---

@pytest.mark.parametrize("edit", [fail_checks, lambda saved: saved["checks"]["results"][0].update(exit_code=False)],
                         ids=["failed", "type"])
def test_checks_changed_during_review_are_not_published(delivery, edit):
    env, left = enrol(delivery), []
    enable(env)
    env[3].hooks["diff_reviewer"] = once(left, env, edit)
    with pytest.raises(StateReconciliationError, match="saved checks differ from the reviewed checks"):
        submit(env)
    assert evidence(env)[1]["checks"] == left[0]["checks"] and published(env) == (0, 0)


def test_unchanged_checks_still_publish(delivery):
    enable(enrol(delivery))
    assert submit(delivery)["status"] == "published" and published(delivery) == (1, 1)


@pytest.mark.parametrize("boundary", ["approval", "intent", "settlement"])
def test_checks_changed_between_gates_are_kept(delivery, monkeypatch, boundary):
    env, left, scm = enrol(delivery), [], delivery[2]
    enable(env)
    act = once(left, env, fail_checks)
    name = "publish" if boundary == "settlement" else "get_issue"
    original = getattr(scm, name)

    def reading(*args, **kwargs):
        saved = env[1].delivery(JOB) or {}
        result = original(*args, **kwargs)
        reviewed = saved.get("reviewed_sha") and not saved.get("publication_intent")
        if boundary == "settlement" or boundary == "approval" and reviewed:
            act()
        return result
    monkeypatch.setattr(scm, name, reading)
    if boundary == "intent":
        gate, count = Delivery._gate, []

        def counted(self, *args):
            gate(self, *args)
            count.append(True)
            if len(count) == 2:
                act()
        monkeypatch.setattr(Delivery, "_gate", counted)
    with pytest.raises(StateReconciliationError, match="saved delivery changed"):
        submit(env)
    assert kept(env, left) and published(env) == ((1, 1) if boundary == "settlement" else (0, 0))


# --- 2. A finished author settles only the dispatch that it was given. ---

def replace_dispatch(saved):
    saved["initial_repair"]["dispatch"] = {"stage": "implementer", "after_attempt": 97}


def commits(saved):
    return int(git(saved["workspace"], "rev-list", "--count", f"{saved['base_sha']}..HEAD"))


@pytest.mark.parametrize("moment", ["turn", "completed", "git"])
def test_successful_author_keeps_a_replacement_dispatch(delivery, monkeypatch, moment):
    env, left, store = enrol(delivery), [], delivery[1]
    replaceable(env, "implementer", partial_work="preserve")
    act = once(left, env, replace_dispatch)
    if moment == "turn":
        env[3].hooks["implementer"] = act
    elif moment == "completed":
        complete = store.complete

        def completed(job, stage, *args, **kwargs):
            result = complete(job, stage, *args, **kwargs)
            if stage == "implementer":
                act()
            return result
        monkeypatch.setattr(store, "complete", completed)
    else:
        run = Delivery._git

        def running(self, workspace, *args, **kwargs):
            if args[0] == "add":
                act()
            return run(self, workspace, *args, **kwargs)
        monkeypatch.setattr(Delivery, "_git", running)
    with pytest.raises(StateReconciliationError):
        submit(env)
    assert kept(env, left) and commits(left[0]) == 0
    assert (env[3].calls.count("implementer"), "diff_reviewer" in env[3].calls) == (1, False)
    row = next(r for r in store.stages(JOB) if r.stage == "implementer")
    assert row.status == ("running" if moment == "turn" else "completed")


@pytest.mark.parametrize("committed", [False, True], ids=["rollback", "lost-ack"])
@pytest.mark.parametrize("moment", ["save", "recording"])
def test_failed_opening_save_keeps_a_later_change(delivery, monkeypatch, committed, moment):
    env, left, store = enrol(delivery), [], delivery[1]
    act, save, failed = once(left, env, replace_dispatch), store.save_delivery, []

    def saving(job, data, **kwargs):
        if (data.get("git_timeout") or {}).get("operation") == "post-author" and not failed:
            failed.append(True)
            if committed:
                save(job, data, **kwargs)
            if moment == "save":
                act()
            raise OSError("fixture disk is full")
        return save(job, data, **kwargs)
    monkeypatch.setattr(store, "save_delivery", saving)
    if moment == "recording":
        before_recording(monkeypatch, act)
    with pytest.raises(StateReconciliationError):
        submit(env)
    assert failed and kept(env, left) and commits(left[0]) == 0


# --- 3. Feedback never restores a value that changed during a provider read. ---

def reading(env, monkeypatch, number, act, answer=None):
    """Call ``act`` during this feedback read, then return or raise ``answer``."""
    feedback, count = env[2].feedback, []

    def read(*args):
        snapshot = feedback(*args)
        count.append(True)
        if len(count) == number:
            act()
            if isinstance(answer, Exception):
                raise answer
            return answer(snapshot) if answer else snapshot
        return snapshot
    monkeypatch.setattr(env[2], "feedback", read)


def other_commit(snapshot):
    return replace(snapshot, sha="0" * 40)


@pytest.mark.parametrize("number,answer,verdict", [
    (1, None, "APPROVE"), (1, other_commit, "APPROVE"), (1, StageBlocked("down", "SCMFailed"), "APPROVE"),
    (2, None, "APPROVE"), (2, None, "REJECT"), (2, None, "UNKNOWN"),
    (2, lambda snapshot: replace(snapshot, findings=()), "APPROVE"),
    (2, other_commit, "APPROVE"), (2, StageBlocked("down", "SCMFailed"), "APPROVE"),
], ids=["first", "first-other-commit", "first-error", "admission", "ignored", "malformed", "obsolete",
        "second-other-commit", "second-error"])
def test_limit_lowered_during_a_feedback_read_is_kept(delivery, monkeypatch, number, answer, verdict):
    env, left = delivery, []
    publish(env)
    change(env, lambda saved: saved.update(repair_limit=2))
    env[2].findings = [finding(env)]
    repair(env)
    env[3].replies["diff_reviewer"] = f"VERDICT: {verdict}"
    rows = env[1].stages(JOB)
    reading(env, monkeypatch, number, once(left, env, lower), answer)
    with pytest.raises(StateReconciliationError):
        submit(env)
    assert kept(env, left) and left[0]["repair_limit"] == 0 and not left[0].get("repairs")
    assert env[1].stages(JOB) == rows and published(env) == (1, 1)
    assert env[3].calls.count("diff_reviewer") == number


def test_exhaustion_keeps_a_change_made_before_it_is_recorded(delivery, monkeypatch):
    env, left = delivery, []
    env[0].projects["demo"].feedback.max_repairs = 0
    publish(env)
    env[2].findings = [finding(env)]
    before_recording(monkeypatch, once(left, env, lambda saved: saved.update(repair_limit=1)))
    with pytest.raises(StateReconciliationError, match="RepairBudgetExhausted"):
        submit(env)
    assert kept(env, left)
    assert left[0]["feedback_receipts"][left[0]["feedback_pending"]]["status"] == "verifying"


def test_watchdog_receipt_keeps_a_limit_lowered_during_its_read(handoff, monkeypatch):  # noqa: F811
    env, left = handoff, []
    assert submit(env)["status"] == "published"
    change(env, lambda saved: saved.update(repair_limit=2))
    env[2].findings = [finding(env)]
    reading(env, monkeypatch, 2, once(left, env, lower))
    with pytest.raises(StateReconciliationError):
        submit(env)
    assert kept(env, left) and len(writes(env)[3]) == 2


def test_verifier_baseline_keeps_a_lowered_limit(delivery, monkeypatch):
    env, left = delivery, []
    publish(env)
    env[2].findings = [finding(env)]
    replaceable(env, "diff_reviewer", partial_work="reset")
    baseline, act = Delivery._baseline_git, once(left, env, lower)

    def changed(self, *args):
        act()
        return baseline(self, *args)
    monkeypatch.setattr(Delivery, "_baseline_git", changed)
    with pytest.raises(StateReconciliationError):
        submit(env)
    assert kept(env, left) and env[3].calls.count("diff_reviewer") == 1


# --- 4. A snapshot of another commit decides nothing. ---

def test_other_commit_snapshot_leaves_the_finding_and_verifier_reusable(delivery, monkeypatch):
    env = delivery
    publish(env)
    env[2].findings = [finding(env)]
    repair(env)
    with monkeypatch.context() as patch:
        reading(env, patch, 2, lambda: None, other_commit)
        result = submit(env)
    assert result["error_code"] == "HeadMismatch" and not result.get("repairs")
    receipt = result["feedback_receipts"][result["feedback_pending"]]
    assert receipt["status"] == "verifying" and receipt["evidence_id"]
    calls = list(env[3].calls)
    result = submit(restart(env))
    assert result["status"] == "published" and len(result["repairs"]) == 1, result
    assert env[3].calls == calls + ["implementer", "diff_reviewer"]  # No second verifier.


# --- 5. After an unknown save, only the record that was read back may be replaced. ---

@pytest.mark.parametrize("committed", [False, True], ids=["rollback", "lost-ack"])
@pytest.mark.parametrize("point", ["settlement", "watchdog", "verifier"])
def test_change_after_an_unknown_save_is_kept(handoff, monkeypatch, point, committed):  # noqa: F811
    env, left, store, failed = handoff, [], handoff[1], []
    name = "finish_run" if point == "verifier" else "save_delivery"
    if point == "verifier":
        assert submit(env)["status"] == "published"
        env[2].findings = [finding(env)]
    original = getattr(store, name)

    def failing(job, data, *args, **kwargs):
        target = {"settlement": lambda: data.get("status") == "published",
                  "watchdog": lambda: "id" in data.get("watchdog_statuses", {}).get("tests", {}),
                  "verifier": lambda: ":feedback:" in job}[point]()
        if target and not failed:
            failed.append(True)
            if committed:
                original(job, data, *args, **kwargs)
            raise sqlite3.OperationalError("PRIVATE")
        return original(job, data, *args, **kwargs)
    monkeypatch.setattr(store, name, failing)
    before_recording(monkeypatch, once(left, env, lambda saved: saved.update(fixture="newer")))
    with pytest.raises(StateReconciliationError) as error:
        submit(env)
    assert failed and "PRIVATE" not in str(error.value) and kept(env, left)


# --- 6. Only a nonnegative integer is a repair limit. ---

LIMITS = pytest.mark.parametrize("limit", [True, False, 0.5, 2.0, -1, "2", None])


@LIMITS
def test_malformed_limit_admits_nothing_and_keeps_the_verifier(delivery, limit):
    env = delivery
    publish(env)
    change(env, lambda saved: saved.update(repair_limit=limit))
    env[2].findings = [finding(env)]
    repair(env)
    rows = env[1].stages(JOB)
    result = submit(env)
    assert result["error_code"] == "FeedbackConflict" and "repair limit" in result["error"], result
    saved = evidence(env)[1]
    assert json.dumps(saved["repair_limit"]) == json.dumps(limit) and not saved.get("repairs")
    assert saved["feedback_receipts"][saved["feedback_pending"]]["status"] == "verifying"
    assert env[1].stages(JOB) == rows
    change(env, lambda saved: saved.update(repair_limit=2))
    calls = list(env[3].calls)
    assert submit(env)["status"] == "published"
    assert env[3].calls == calls + ["implementer", "diff_reviewer"]


@LIMITS
def test_malformed_limit_resumes_no_repair(delivery, monkeypatch, limit):
    env, _ = interrupted_repair(delivery, monkeypatch)
    change(env, lambda saved: saved.update(repair_limit=limit))
    calls = list(env[3].calls)
    assert submit(env)["error_code"] == "FeedbackConflict" and env[3].calls == calls
    change(env, lambda saved: saved.update(repair_limit=2))
    assert submit(env)["status"] == "published"


@pytest.mark.parametrize("limit,code", [(0, "RepairBudgetExhausted"), (True, "FeedbackConflict")])
def test_admission_itself_enforces_the_budget(delivery, monkeypatch, limit, code):
    """The caller's own comparison is not the boundary: the transaction refuses before it resets a stage."""
    env, start, seen = delivery, delivery[1].start_repair, []
    publish(env)
    env[2].findings = [finding(env)]

    def admitted(job, proposed, owner, *, expected):
        saved = change(env, lambda saved: saved.update(repair_limit=limit))
        seen.append(evidence(env)[0])
        return start(job, {**proposed, "repair_limit": limit}, owner, expected=saved)
    monkeypatch.setattr(env[1], "start_repair", admitted)
    result = submit(env)
    assert result["error_code"] == code and not result.get("repairs")
    assert evidence(env)[0]["stages"] == seen[0]["stages"]
