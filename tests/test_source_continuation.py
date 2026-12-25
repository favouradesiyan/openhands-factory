"""Auth direction, lease fencing, base advance and publication exclusions. No live helper."""
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.scm import git
from test_delivery import delivery, enable, submit  # noqa: F401
from test_feedback import finding, publish, repair, restart
from test_git_drain import DRAIN, JOB
from test_initial_repair import initial  # noqa: F401
from test_failure_recording import tables
from test_source_check import (PLATFORM, ROLES, STAGE, at_check, durable, enrol, interrupt,
                               operations)  # noqa: F401


# --- auth_recovery ---

@pytest.mark.parametrize("saved,code,caller,admitted", [
    (True, "SCMAuthRequired", None, False), (True, "SCMAuthRequired", False, False), (True, "GitFailed", None, False),
    (None, "GitFailed", True, False), (None, None, True, False), (None, "SCMAuthRequired", False, False),
    (None, "SCMAuthRequired", "yes", False), (True, "SCMAuthRequired", 1, False),
    (1, "SCMAuthRequired", True, False), (False, "SCMAuthRequired", True, True),
    (None, "SCMAuthRequired", True, True), (True, "GitFailed", True, True), (None, "SCMAuthRequired", None, True)])
def test_auth_recovery_only_moves_to_true(delivery, monkeypatch, saved, code, caller, admitted):
    env, original, state = enrol(delivery), Delivery._source_check, []

    def put(record, value):
        record.pop("auth_recovery", None)
        if value is not None:
            record["auth_recovery"] = value

    def check(self, data, lease):
        if not state:
            data["error_code"] = code
            put(data, saved)
            self.store.save_delivery(JOB, data, owner=lease.owner)
            put(data, caller)
            state.append(tables(env))
        return original(self, data, lease)
    monkeypatch.setattr(Delivery, "_source_check", check)
    if admitted:
        at_check(monkeypatch, 0, interrupt)
        with pytest.raises(KeyboardInterrupt):
            submit(env)
        now = durable(env)[0]
        assert now["git_timeout"]["operation"] == "source-check"
        assert now.get("auth_recovery") == (True if saved or caller else None)
    else:
        with pytest.raises(StateReconciliationError):
            submit(env)
        assert tables(env) == state[0]
    assert env[3].calls == []


# --- lease ---

@pytest.mark.parametrize("released", [False, True], ids=["held", "released"])
@pytest.mark.parametrize("when", ["before-marker", "during-check"])
def test_restored_values_do_not_readmit_an_expired_owner(delivery, monkeypatch, when, released):
    """A real successor claims, changes the checkpoint, restores it exactly, and may leave."""
    env, snapshots = enrol(delivery), []

    def handoff(self):
        from oh_factory.state import StateStore
        with sqlite3.connect(env[0].state_db) as db:
            db.execute("UPDATE leases SET expires=0 WHERE job_id=?", (JOB,))
        other = StateStore(env[0].state_db)
        try:
            assert other.claim(JOB, "successor", 60, project="demo", global_limit=9, project_limit=9)
            first = durable(env)[0]
            changed = json.loads(json.dumps(first))
            changed["initial_repair"]["owned_head"] = "0" * 40
            other.save_delivery(JOB, changed, owner="successor")
            assert durable(env)[0]["initial_repair"]["owned_head"] == "0" * 40
            other.save_delivery(JOB, first, owner="successor")
            if released:
                other.release(JOB, "successor")
        finally:
            other.close()
        snapshots.append(tables(env))
    if when == "before-marker":
        marked = Delivery._marked_git

        def opening(self, data, lease, operation, author_finished=False):
            if operation == "source-check" and not snapshots:
                handoff(self)  # The comparison has already passed.
            return marked(self, data, lease, operation, author_finished)
        monkeypatch.setattr(Delivery, "_marked_git", opening)
    else:
        at_check(monkeypatch, 0, lambda self, data: handoff(self))
    with pytest.raises(StageBlocked) as raised:
        submit(env)
    assert raised.value.code == "LeaseLost" and len(snapshots) == 1
    assert tables(env) == snapshots[0] and env[3].calls == []


# --- source advance ---

def advance(env):
    """Another delivery merges: the provider's base moves, the pinned checkout does not."""
    scm, base = env[2], env[0].projects["demo"].base_branch
    data = durable(env)[0]
    old = scm.base_heads[base]
    assert data["base_sha"] == old
    scm.base_heads[base] = git(Path(data["workspace"]), "commit-tree", f"{old}^{{tree}}", "-p", old, "-m", "Advance")
    assert scm.base_heads[base] != old


HISTORY = pytest.mark.parametrize("repaired", [False, True], ids=["first-pass", "after-repair"])


def stop_at(env, monkeypatch, n, repaired):
    """Interrupt at ROLES[n]'s check, optionally after one charged initial repair."""
    project, agents = env[0].projects["demo"], env[3]
    if repaired and n >= 2:  # An earlier stage reruns only after a rejected plan.
        project.checks = ["test -f fixed.txt"]

        def implement(workspace):
            name = "fixed.txt" if agents.calls.count("implementer") > 1 else "draft.txt"
            (workspace / name).write_text("x")
        agents.hooks["implementer"] = implement
    original = Delivery._source_check

    def check(self, data, lease):
        stage = next(r.stage for r in self.store.stages(JOB) if r.status != "completed")
        if stage == ROLES[n] and bool(data["initial_repair"]["receipts"]) == repaired:
            with monkeypatch.context() as cut:
                cut.setattr(Delivery, "_initial_workspace", interrupt)
                return original(self, data, lease)
        return original(self, data, lease)
    with monkeypatch.context() as m:
        m.setattr(Delivery, "_source_check", check)
        with pytest.raises(KeyboardInterrupt):
            submit(env)


TIMING = pytest.mark.parametrize("timing", ["before", "after"])


def drain(env, calls, timing, before):
    if timing == "before":
        advance(env)
    assert durable(env)[0]["git_timeout"]["operation"] == "source-check"
    assert submit(env)["error_code"] == DRAIN and env[3].calls == calls and env[2].pushes == 0
    reconcile_delivery(env)
    assert durable(env)[1:] == before[1:]
    kept(before, durable(env))
    if timing == "after":
        advance(env)


def kept(before, now):
    assert now[2][:len(before[2])] == before[2]
    done = {r["stage"]: r for r in before[1] if r["status"] == "completed"}
    assert {r["stage"]: r for r in now[1] if r["stage"] in done} == done
    for key in ("receipts", "limit", "version", "commands"):
        assert now[0]["initial_repair"][key] == before[0]["initial_repair"][key]
    for key in ("base_sha", "checkout_source", "checks", "issue_snapshot", "created_at", "workspace"):
        if before[0].get(key) is not None:
            assert now[0].get(key) == before[0][key], key


@TIMING
@PLATFORM
@STAGE
@HISTORY
@pytest.mark.parametrize("publication", ["dry-run", "enabled"])
def test_base_advance_keeps_the_pinned_outcome(initial, monkeypatch, platform, n, repaired, publication, timing):
    env = enrol(initial[0], platform)
    env[0].projects["demo"].publication = publication
    if repaired and n < 2:
        env[3].replies["plan_reviewer"] = "Fix.\nVERDICT: REJECT"
        env[3].hooks["plan_reviewer"] = lambda ws: env[3].replies.update(
            plan_reviewer="Fix.\nVERDICT: REJECT" if env[3].calls.count("plan_reviewer") == 1 else "VERDICT: APPROVE")
    stop_at(env, monkeypatch, n, repaired)
    before, calls = durable(env), list(env[3].calls)
    assert len(before[0]["initial_repair"]["receipts"]) == repaired
    env = restart(env)
    env[-1].executor_factory = initial[2]
    drain(env, calls, timing, before)
    result = submit(env)
    enabled = publication == "enabled"
    assert result["status"] == ("published" if enabled else "dry-run"), result.get("error")
    now = durable(env)
    kept(before, now)
    assert env[3].calls == calls + ROLES[n:]
    assert len(now[2]) == len(before[2]) + len(ROLES[n:])
    assert result["base_sha"] != env[2].base_heads["main"]
    assert (env[2].pushes, env[2].creates, env[2].updates) == (enabled, enabled, 0)
    assert submit(env)["reviewed_sha"] == result["reviewed_sha"]
    assert (env[2].pushes, env[2].creates, env[2].updates) == (enabled, enabled, 0)
    assert env[3].calls == calls + ROLES[n:]


@TIMING
@PLATFORM
@STAGE
@pytest.mark.parametrize("refusal", ["remote-branch", "token", "requirements"])
def test_base_advance_keeps_existing_refusals(delivery, monkeypatch, platform, n, refusal, timing):
    if refusal == "token" and platform == "github":
        pytest.skip("GitLab publication guard")
    env = enrol(delivery, platform)
    enable(env)
    stop_at(env, monkeypatch, n, False)
    before, calls = durable(env), list(env[3].calls)
    env = restart(env)
    drain(env, calls, timing, before)
    scm = env[2]
    if refusal == "remote-branch":
        scm.remote, code, ran = "f" * 40, "HeadMismatch", ROLES[n:]
    elif refusal == "token":
        def deny():
            raise StageBlocked("fixture denial", "GitLabPublicationUnverified")
        monkeypatch.setattr(scm, "require_safe_publication", deny)
        code, ran = "GitLabPublicationUnverified", []
    else:
        scm.issues[3] = replace(scm.issues[3], body="Changed.")
        code, ran = "RequirementsChanged", []
    result = submit(env)
    assert result["error_code"] == code, result
    now = durable(env)
    kept(before, now)
    added = now[2][len(before[2]):]
    if refusal == "token":
        # Existing GitLab admission records a block before starting the first pending attempt.
        event, = added
        assert tuple(event)[:-1] == (JOB, ROLES[n], 0, None, "blocked", f"{code}: fixture denial")
        assert now[1][n]["attempts"] == 0
    else:
        assert [event["stage"] for event in added] == ran
    assert env[3].calls == calls + ran and scm.pushes == scm.creates == 0


# --- published work ---

@PLATFORM
def test_enrolled_published_repair_and_verifier_are_excluded(delivery, monkeypatch, operations, platform):
    env = enrol(delivery, platform)
    old = publish(env)
    policy = durable(env)[0]["initial_repair"]
    assert policy["limit"] == 5 and policy["version"] == 2 and old["draft_url"]
    operations.clear()
    checks, original = [], Delivery._initial_workspace
    monkeypatch.setattr(Delivery, "_initial_workspace", lambda self, data: checks.append(1) or original(self, data))
    env[2].findings = [finding(env)]
    repair(env)
    result = submit(env)
    assert result["status"] == "published" and "source-check" not in operations and checks == []
    assert operations.count("post-author") == 1
    receipt, = result["feedback_receipts"].values()
    assert receipt["status"] == "repaired" and receipt["evidence_id"] and "APPROVE" in receipt["verification"]
    verifier = env[1].stages(f"{JOB}:feedback:{result['repairs'][0]['receipt']}")
    assert [(r.status, r.attempts, r.input_sha) for r in verifier] == [("completed", 1, old["reviewed_sha"])]
    assert env[3].calls == ROLES + ["diff_reviewer", "implementer", "diff_reviewer"]
    assert (env[2].pushes, env[2].creates, env[2].updates) == (2, 1, 1)
    assert len(result["repairs"]) == 1 and durable(env)[0]["initial_repair"] == policy


@STAGE
@pytest.mark.parametrize("retained", [{"draft_number": 7}, {"repairs": [{"attempt": 1, "status": "published"}]}],
                         ids=["draft-number", "repair-history"])
def test_retained_publication_evidence_without_url_is_excluded(delivery, monkeypatch, operations, retained, n):
    env = enrol(delivery)
    enable(env)
    original, armed = Delivery._initial_workspace, []

    def saw(self, data):
        armed.append(data.get("git_timeout"))
        return original(self, data)
    # Stop before the check, so that no marker is involved in building the retained row.
    admission = Delivery._check_dependency_admission
    with monkeypatch.context() as m:
        seen = []

        def stop(self, issue, data):
            seen.append(1)
            if len(seen) == n + 1:
                raise KeyboardInterrupt
            return admission(self, issue, data)
        m.setattr(Delivery, "_check_dependency_admission", stop)
        with pytest.raises(KeyboardInterrupt):
            submit(env)
    data = env[1].delivery(JOB)
    data.update(retained)
    env[1].save_delivery(JOB, data)
    before, calls = durable(env), list(env[3].calls)
    env = restart(env)
    operations.clear()
    monkeypatch.setattr(Delivery, "_initial_workspace", saw)
    result = submit(env)
    assert "source-check" not in operations and armed == []
    now = durable(env)
    kept(before, now)
    # Retained publication evidence without its completed review now refuses before any agent.
    assert result["error_code"] == "PublicationBlocked", result
    assert env[3].calls == calls and env[2].pushes == env[2].creates == env[2].updates == 0
    assert all(now[0][k] == v for k, v in retained.items())
