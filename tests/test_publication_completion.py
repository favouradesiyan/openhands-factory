"""Retries bind to saved commits and completion proof (#26). Real local Git and SQLite, fake agents and SCM."""
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.scm import git
from test_autofix import autofix, discover_one, ready  # noqa: F401
from test_autofix_recovery import bot_receipt, legacy_proof
from test_delivery import delivery, new_head, submit  # noqa: F401
from test_feedback import finding, interrupted_repair, restart
from test_gate_drain import DRAIN, JOB, ROLES, arrive, evidence, history, writes
from test_initial_repair import initial, reopen  # noqa: F401
from test_source_check import aborted, enrol
from test_watchdog_status import handoff  # noqa: F401


# --- A saved commit is verified before anything is staged. ---

def refused_after_review(env, monkeypatch, act, *, repairing=False):
    """Change the checkout inside the first gate of a reviewed commit."""
    gate, workspace = Delivery._gate, []
    with monkeypatch.context() as patch:
        def changed(self, data, path, sha, *args):
            if not workspace and (not repairing or data.get("repair") and sha != data["repair"]["from_sha"]):
                workspace.append(Path(path))
                act(workspace[0])
            return gate(self, data, path, sha, *args)
        patch.setattr(Delivery, "_gate", changed)
        assert submit(env)["error_code"] in ("DirtyWorkspace", "HeadMismatch")
    return workspace[0]


def assert_refusal_keeps(env, workspace, code):
    checkout = lambda: (git(workspace, "rev-parse", "HEAD"), git(workspace, "ls-files", "-s"),
                        git(workspace, "status", "--porcelain"))
    before, saved, calls, written = checkout(), evidence(env), list(env[3].calls), writes(env)
    for _ in range(2):
        result = submit(env)
        assert result["error_code"] == code, result
        assert checkout() == before, "a refused retry changed the checkout"
        now = evidence(env)
        assert now[0] == saved[0] and now[1]["checks"] == saved[1]["checks"]
        assert now[1].get("repair") == saved[1].get("repair") and "git_timeout" not in now[1]
        assert env[3].calls == calls and writes(env) == written


@pytest.mark.parametrize("repairing", [False, True], ids=["unpublished", "repair"])
@pytest.mark.parametrize("change", ["stray", "edit", "head"])
def test_retry_never_commits_changes_made_after_review(handoff, monkeypatch, repairing, change):  # noqa: F811
    env = handoff
    if repairing:
        arrive(env, "after-verifier")
    act = {"stray": lambda ws: (ws / "late.txt").write_text("late\n"),
           "edit": lambda ws: (ws / "answer.txt").write_text("43\n"), "head": new_head}[change]
    workspace = refused_after_review(env, monkeypatch, act, repairing=repairing)
    env = restart(env)
    assert_refusal_keeps(env, workspace, "HeadMismatch" if change == "head" else "DirtyWorkspace")
    if change == "head":
        git(workspace, "reset", "--hard", "HEAD^")
    elif change == "edit":
        git(workspace, "checkout", "--", "answer.txt")
    else:
        assert (workspace / "late.txt").read_text() == "late\n"
        (workspace / "late.txt").unlink()
    calls = list(env[3].calls)
    result = submit(env)
    assert result["status"] == "published" and not result["error_code"], result
    assert env[3].calls == calls and writes(env)[:3] == ((2, 1, 1) if repairing else (1, 1, 0))


def test_enrolled_commit_without_an_intent_has_the_same_rule(initial, monkeypatch):  # noqa: F811
    """A revision that changes nothing keeps HEAD and records no commit intent."""
    env = initial[0]
    env[2].status_calls = []
    env[3].hooks["diff_reviewer"] = lambda ws: env[3].replies.update(
        diff_reviewer="Case fails.\nVERDICT: REJECT" if env[3].calls.count("diff_reviewer") == 1
        else "VERDICT: APPROVE")
    workspace = refused_after_review(env, monkeypatch, lambda ws: (ws / "late.txt").write_text("late\n"))
    assert "commit_intent" not in env[1].delivery(JOB)["initial_repair"]
    env = reopen(initial)
    assert_refusal_keeps(env, workspace, "DirtyWorkspace")
    (workspace / "late.txt").unlink()
    assert submit(env)["status"] == "dry-run"
    env[1].close()


# --- A completed planner or reviewer settles its dispatch in the same transaction. ---

def fail_completion(env, patch, stage, boundary):
    """Fail around one completion; "rollback" is SQLite undoing it at its last write."""
    store, complete, stages, armed = env[1], env[1].complete, env[1].stages, []

    def completed(job, role, *args, **kwargs):
        if (job, role) != (JOB, stage):
            return complete(job, role, *args, **kwargs)
        if boundary == "rollback":
            return aborted(store, "deliveries" if stage != "implementer" else "stages",
                           lambda: complete(job, role, *args, **kwargs), "fixture")
        result = complete(job, role, *args, **kwargs)
        if boundary == "crash":
            raise KeyboardInterrupt
        if boundary == "ack":
            raise sqlite3.OperationalError("fixture acknowledgement lost")
        armed.append(True)
        return result

    def read(job):
        if armed:
            armed.clear()
            raise sqlite3.OperationalError("fixture readback failed")
        return stages(job)
    patch.setattr(store, "complete", completed)
    patch.setattr(store, "stages", read)


def interrupted_completion(env, monkeypatch, stage, boundary):
    with monkeypatch.context() as patch:
        fail_completion(env, patch, stage, boundary)
        with pytest.raises(KeyboardInterrupt if boundary == "crash" else StateReconciliationError):
            submit(env)
    return evidence(env)[1], next(r for r in env[1].stages(JOB) if r.stage == stage)


def finish(env, stage, attempts, budget):
    calls = list(env[3].calls)
    contributors = env[1].contributing_models(JOB, stage)
    result = submit(env)
    assert result["status"] == "published" and not result["error_code"], result
    assert env[3].calls == calls + ROLES[ROLES.index(stage) + 1:]
    row = next(r for r in env[1].stages(JOB) if r.stage == stage)
    assert row.attempts == attempts and env[1].contributing_models(JOB, stage) == contributors
    assert "dispatch" not in result["initial_repair"] and "clean_retry" not in result["initial_repair"]
    assert {k: result["initial_repair"][k] for k in budget} == budget
    return result


NON_AUTHORS = pytest.mark.parametrize("stage", ["planner", "plan_reviewer", "diff_reviewer"])


@NON_AUTHORS
@pytest.mark.parametrize("boundary", ["ack", "readback", "crash"])
def test_committed_completion_resumes_without_a_drain(handoff, monkeypatch, stage, boundary):  # noqa: F811
    env = enrol(handoff)
    saved, row = interrupted_completion(env, monkeypatch, stage, boundary)
    assert row.status == "completed" and "dispatch" not in saved["initial_repair"]
    budget = {k: saved["initial_repair"][k] for k in ("receipts", "limit", "commands")}
    result = finish(restart(env), stage, 1, budget)
    assert not result.get("recovery") and not result.get("recoveries"), "a false drain was attested"


@NON_AUTHORS
def test_rolled_back_completion_keeps_its_dispatch_until_a_drain(handoff, monkeypatch, stage):  # noqa: F811
    env = enrol(handoff)
    saved, row = interrupted_completion(env, monkeypatch, stage, "rollback")
    assert row.status == "running" and row.output is None
    assert saved["initial_repair"]["dispatch"] == {"stage": stage, "after_attempt": 0}
    assert not [a for a in env[1].attempt_log(JOB, stage) if a["outcome"] == "completed"]
    env = restart(env)
    calls = list(env[3].calls)
    assert submit(env)["error_code"] == DRAIN and env[3].calls == calls
    reconcile_delivery(env)
    # The replacement attempt also loses its acknowledgement; its older retry proof must not survive.
    saved, row = interrupted_completion(env, monkeypatch, stage, "ack")
    assert row.status == "completed" and row.attempts == 2
    assert not {"dispatch", "clean_retry"} & saved["initial_repair"].keys()
    finish(restart(env), stage, 2, {k: saved["initial_repair"][k] for k in ("receipts", "limit", "commands")})


def test_author_completion_keeps_its_dispatch_for_the_commit(handoff, monkeypatch):  # noqa: F811
    env = enrol(handoff)
    saved, row = interrupted_completion(env, monkeypatch, "implementer", "ack")
    assert row.status == "completed"
    assert saved["initial_repair"]["dispatch"] == {"stage": "implementer", "after_attempt": 0}
    env = restart(env)
    calls = list(env[3].calls)
    assert submit(env)["error_code"] == DRAIN and env[3].calls == calls


@pytest.mark.parametrize("change", ["stage", "attempt", "type", "version"])
@pytest.mark.parametrize("boundary", ["ack", "normal"])
def test_unmatched_dispatch_is_not_settled(handoff, monkeypatch, change, boundary):  # noqa: F811
    env = enrol(handoff)

    def alter(ws):
        with sqlite3.connect(env[0].state_db) as db:
            data = json.loads(db.execute("SELECT data FROM deliveries").fetchone()[0])
            policy = data["initial_repair"]
            if change == "version":
                policy["version"] = 1
            else:
                policy["dispatch"].update({"stage": {"stage": "planner"}, "attempt": {"after_attempt": 1},
                                           "type": {"after_attempt": False}}[change])
            db.execute("UPDATE deliveries SET data=?", (json.dumps(data),))
    env[3].hooks["plan_reviewer"] = alter
    if boundary == "ack":
        saved, row = interrupted_completion(env, monkeypatch, "plan_reviewer", "ack")
    else:
        submit(env)
        saved = env[1].delivery(JOB)
        row = next(r for r in env[1].stages(JOB) if r.stage == "plan_reviewer")
    assert row.status == "completed" and saved["initial_repair"]["dispatch"]
    env = restart(env)
    calls = list(env[3].calls)
    assert submit(env)["error_code"] == ("InitialRepairConflict" if change == "version" else DRAIN)
    assert env[3].calls == calls
    assert evidence(env)[1]["initial_repair"]["dispatch"] == saved["initial_repair"]["dispatch"]


# --- Automatic repair needs the selected receipt's proof before it spends anything. ---

COMPLETED = " WHERE job_id=? AND stage='diff_reviewer' AND outcome='completed'"
FINISHED = " WHERE job_id=? AND stage='diff_reviewer' AND event='finished'"
PROOFS = ["verifier-digest", "verifier-event", "verifier-text", "review-digest", "review-event", "review-model",
          "approval", "commands", "command-result"]


def damage(store, job, change):
    """Lose or alter one part of the evidence behind an admitted repair."""
    data = store.delivery(job)
    target = f"{job}:feedback:{data['repair']['receipt']}" if change.startswith("verifier") else job
    with store.db:
        if change.endswith("digest"):
            store.db.execute("UPDATE attempts SET detail=json_remove(detail,'$.output_sha256')" + COMPLETED, (target,))
        elif change.endswith("event"):
            store.db.execute("DELETE FROM stage_events" + FINISHED, (target,))
        elif change == "review-model":
            store.db.execute("UPDATE stage_events SET data=json_set(data,'$.models','[null]')" + FINISHED, (target,))
        elif change == "verifier-text":
            store.db.execute("UPDATE stages SET output='Changed.\nVERDICT: APPROVE' WHERE job_id=?", (target,))
        else:
            repair = data["repair"]
            if change == "approval":
                repair["prior_review_approval"] = "Changed.\nVERDICT: APPROVE"
            elif change == "commands":
                repair["prior_checks"]["results"] = []
            else:
                repair["prior_checks"]["results"][0]["exit_code"] = False
            store.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), job))


@pytest.mark.parametrize("change", PROOFS)
def test_polling_charges_no_resume_for_an_unproven_repair(delivery, monkeypatch, change):  # noqa: F811
    env, saved = interrupted_repair(delivery, monkeypatch)
    env[2].status_calls = []
    saved.pop("job_id")
    saved.update(error_code="SCMFailed", interrupted_error=None)
    env[1].save_delivery(JOB, saved)
    damage(env[1], JOB, change)
    before, calls, written = evidence(env), list(env[3].calls), writes(env)
    assert env[-1].tick("demo", env[2]) is None
    assert evidence(env) == before and "resume_attempts" not in before[1]["repairs"][-1]
    assert env[3].calls == calls and writes(env) == written
    assert submit(env)["error_code"] == "FeedbackConflict"
    assert env[3].calls == calls and writes(env) == written


def test_proven_repair_resumes_beside_an_unselected_finding(delivery, monkeypatch):  # noqa: F811
    env, saved = interrupted_repair(delivery, monkeypatch)
    extra = finding(env, id="unselected")
    saved.pop("job_id")
    saved.update(error_code="SCMFailed", interrupted_error=None)
    saved["feedback_receipts"][extra.key] = {"finding": asdict(extra), "status": "verifying"}
    env[1].save_delivery(JOB, saved)
    result = env[-1].tick("demo", env[2])
    assert result["status"] == "published" and result["repairs"][0]["resume_attempts"] == 1, result
    assert result["feedback_receipts"][extra.key]["status"] == "obsolete"


@pytest.mark.parametrize("change", [None, "verifier-digest", "review-digest"])
def test_saved_base_discovery_needs_the_same_proof(autofix, monkeypatch, change):  # noqa: F811
    f, sandbox, scm, agents, _ = autofix
    f.policy.max_outstanding = f.policy.max_verifications = 1
    original, number = ready(autofix, discover_one(autofix))
    job = f.c.submit("demo", number)["job_id"]
    scm.findings = [bot_receipt(f, scm, "selected")]
    admit = f.store.start_repair

    def interrupted(*args, **kwargs):
        admit(*args, **kwargs)
        raise RuntimeError("after durable reservation")
    with monkeypatch.context() as patch:
        patch.setattr(f.store, "start_repair", interrupted)
        assert f.c.tick("demo")["error_code"] == "RuntimeError"
    data = f.store.delivery(job)
    data.update(error_code="VerificationRequired", status="blocked")
    f.store.save_delivery(job, data)
    legacy_proof(f, original["fingerprint"])
    if change:
        damage(f.store, job, change)
    calls, probes, saved = list(sandbox.calls), len(sandbox.probes), f.store.finding(original["fingerprint"])
    scan = f.discover()
    if change:
        assert not scan["pinned"] and scan["attempts"] == 0
        assert sandbox.calls == calls and len(sandbox.probes) == probes
        assert f.store.finding(original["fingerprint"]) == saved
    else:
        assert scan["pinned"]["fingerprint"] == original["fingerprint"] and scan["attempts"] == 1


# --- A settled enrolled draft keeps its published commands without its URL. ---

def lost_url(env, **changes):
    assert submit(env)["status"] == "published"
    saved = env[1].delivery(JOB)
    url = saved.pop("draft_url")
    saved.update(changes)
    env[1].save_delivery(JOB, saved)
    env[0].projects["demo"].checks = ["false"]
    return url, saved


@pytest.mark.parametrize("watchdog", [False, True])
def test_settled_draft_restores_its_url_after_commands_change(handoff, watchdog):  # noqa: F811
    env = enrol(handoff)
    url, saved = lost_url(env)
    env[0].projects["demo"].watchdog_statuses = watchdog
    note = finding(env)
    env[2].findings = [note]
    env[3].replies["diff_reviewer"] = "VERDICT: REJECT"
    calls, written = list(env[3].calls), writes(env)
    env = restart(env)
    result = submit(env)
    assert result["draft_url"] == url and result["checks"] == saved["checks"]
    assert result["initial_repair"] == saved["initial_repair"] and writes(env) == written
    if watchdog:  # The handoff itself still requires evidence for the current commands.
        assert result["error_code"] == "PublicationBlocked" and env[3].calls == calls
    else:
        assert result["status"] == "published" and not result["error_code"], result
        assert result["feedback_receipts"][note.key]["status"] == "ignored"
        assert env[3].calls == calls + ["diff_reviewer"]


@pytest.mark.parametrize("change,code", [
    ("number", "DraftMismatch"), ("intent", "InitialRepairConflict"), ("repair", "InitialRepairConflict"),
    ("review", "InitialRepairConflict"), ("commands", "InitialRepairConflict"),
    ("writer", DRAIN), ("marker", DRAIN), ("timeout", DRAIN)])
def test_unsettled_or_interrupted_work_keeps_its_gates(handoff, change, code):  # noqa: F811
    env = enrol(handoff)
    _, saved = lost_url(env)
    sha = saved["reviewed_sha"]
    if change == "number":
        saved["draft_number"] += 1
    elif change == "intent":
        saved["publication_intent"] = {"expected": None, "sha": sha}
    elif change == "repair":
        saved["repair"] = {"from_sha": sha}
        saved["repairs"] = [{"from_sha": sha}]
    elif change == "commands":
        saved["checks"]["results"] = []
    elif change == "marker":
        saved["git_timeout"] = {"run_id": "fixture", "operation": "delivery-gate", "at": 0, "pending": True}
    elif change == "timeout":
        saved["checks"]["timed_out"] = True
    env[1].save_delivery(JOB, saved)
    with env[1].db:
        if change == "review":
            env[1].db.execute("UPDATE stages SET output='Changed.\nVERDICT: APPROVE' WHERE stage='diff_reviewer'")
        elif change == "writer":
            env[1].db.execute("UPDATE stages SET status='running' WHERE stage='implementer'")
    before, calls, written = evidence(env), list(env[3].calls), writes(env)
    result = submit(restart(env))
    assert result["error_code"] == code and not result.get("draft_url"), result
    now = evidence(env)
    assert now[0] == before[0] and env[3].calls == calls and writes(env) == written
    if change != "repair":  # A refused repair records its own error.
        assert history(now[1]) == history(before[1])


def test_rewound_dispatch_after_a_prior_review_is_not_settled(initial):
    env = initial[0]
    def review(ws):
        if env[3].calls.count("plan_reviewer") == 1:
            env[3].replies["plan_reviewer"] = "Missing acceptance case.\nVERDICT: REJECT"
            return
        env[3].replies["plan_reviewer"] = "VERDICT: APPROVE"
        with sqlite3.connect(env[0].state_db) as db:
            data = json.loads(db.execute("SELECT data FROM deliveries").fetchone()[0])
            assert data["initial_repair"]["dispatch"] == {"stage": "plan_reviewer", "after_attempt": 1}
            data["initial_repair"]["dispatch"]["after_attempt"] = 0
            db.execute("UPDATE deliveries SET data=?", (json.dumps(data),))
    env[3].hooks["plan_reviewer"] = review
    result = submit(env)
    assert result["error_code"] == DRAIN, result
    assert result["initial_repair"]["dispatch"] == {"stage": "plan_reviewer", "after_attempt": 0}
    assert len(result["initial_repair"]["receipts"]) == 1
    assert env[3].calls == ["planner", "plan_reviewer", "planner", "plan_reviewer"]


def test_explicit_repair_runs_current_commands_after_validating_prior_proof(delivery, monkeypatch):
    env, _ = interrupted_repair(delivery, monkeypatch)
    commands = ["test -f validation.txt"]
    env[0].projects["demo"].checks = commands
    result = submit(env)
    assert result["status"] == "published", (result["error_code"], result["error"])
    assert result["checks"]["commands"] == commands
    assert result["checks"]["status"] == "passed"
