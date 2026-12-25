"""Git killed by a signal outside every marked window also needs an attested drain (#26).

The two ``live_helper`` tests SIGKILL a real Git whose filter keeps running. The others inject the
return code -9 into ordinary local Git. Tests named ``known_limitation`` record what happens when the
first marker save is not stored: they assert the unsafe retry, not safety. Source checks and the
publication gate save their marker before Git, so those cases assert safety instead.
"""
import json
import sqlite3
import sys
import threading
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest

from conftest import reconcile_delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import ConfigError, StageBlocked, StateReconciliationError
from oh_factory.lease import Lease
from oh_factory.scm import git
from test_autofix import autofix  # noqa: F401
from test_baseline_drain import fail_once, finish, kill_git, prepare_reset
from test_delivery import delivery, enable, submit  # noqa: F401
from test_feedback import finding, publish, repair, restart
from test_git_drain import DRAIN, JOB, expire, helper, replacing  # noqa: F401
from test_gitlab import API, verified_checkout
from test_initial_repair import initial  # noqa: F401
from test_lease_recovery import attest
from test_post_author_drain import MODES, pending
from test_review_recovery import blocked
from test_writer_handoff import stage

ROLES = ["planner", "plan_reviewer", "implementer", "diff_reviewer"]


def budgets(data):
    """Counters that neither an interruption nor its drain may spend."""
    policy = data.get("initial_repair", {})
    return (len(data.get("repairs", [])), [r.get("resume_attempts", 0) for r in data.get("repairs", [])],
            data.get("repair_limit"), policy.get("receipts"), policy.get("limit"))


# --- A real SIGKILL with a live filter. ---

@pytest.mark.parametrize("mode", ["published-tick", "enrolled-submit"])
def test_live_helper_of_killed_git_refuses_every_successor_until_drained(delivery, helper, tmp_path, mode):  # noqa: F811
    """Uses no new API, so it also demonstrates the overlap on the original source."""
    published = mode == "published-tick"
    _, _, scm, agents, _ = delivery
    if published:
        publish(delivery)
        scm.findings = [finding(delivery)]
        repair(delivery)
    else:
        delivery[0].projects["demo"].initial_max_repairs = 5
    role = "diff_reviewer" if published else "planner"
    turns = 7 if published else 1  # The published repair's own reviewer, not its feedback verifier.

    def configure(workspace):
        if len(agents.calls) == turns:
            helper.configure(workspace, "Base\n")  # Committed content: only the late write is a change.
    agents.hooks[role] = configure
    watcher = threading.Thread(target=kill_git, args=(helper, tmp_path), daemon=True)
    watcher.start()
    failed = submit(delivery)
    watcher.join(30)
    assert not watcher.is_alive()
    assert failed["error_code"] == "GitFailed" and "exit -9" in failed["error"], failed
    assert helper.alive() and not helper.git_alive()
    calls, pushes, spent = list(agents.calls), scm.pushes, budgets(failed)
    assert len(calls) == turns
    workspace = Path(failed["workspace"])
    # Git is dead. Its stale lock would otherwise stop the original source before it shows the harm.
    (workspace / ".git" / "index.lock").unlink(missing_ok=True)

    delivery = restart(delivery)  # noqa: F811
    ticked = delivery[-1].tick("demo", scm) if published else None
    refused = submit(delivery)
    assert helper.alive() and not (workspace / "late.txt").exists()
    assert agents.calls == calls and scm.pushes == pushes, "a successor ran beside the live helper"
    assert ticked is None and refused["error_code"] == DRAIN and budgets(refused) == spent

    helper.release()
    assert not helper.alive()
    (workspace / "late.txt").rename(tmp_path / "preserved-late.txt")
    (workspace / ".git" / "index.lock").unlink(missing_ok=True)
    factory = Delivery(delivery[-1], "demo", scm)
    manifest = factory.reconcile_interrupted(JOB)
    item, = manifest["items"]
    assert item["git"] and item["run_id"] == failed["git_timeout"]["run_id"]
    with pytest.raises(ConfigError, match="explicit evidence"):
        factory.reconcile_interrupted(JOB, manifest)
    assert submit(delivery)["error_code"] == DRAIN and agents.calls == calls and scm.pushes == pushes
    factory.reconcile_interrupted(JOB, attest(manifest))

    result = submit(delivery)
    assert result["status"] == ("published" if published else "dry-run"), result
    assert agents.calls == (calls if published else ROLES) and scm.pushes == pushes + published
    assert budgets(result) == spent
    assert result["recoveries"][-1]["git_timeout"] == failed["git_timeout"]
    if published:
        assert delivery[-1].tick("demo", scm) is None and scm.pushes == pushes + 1
    delivery[1].close()


# --- Injected signals, including the two newly marked source checks. ---

@dataclass
class Case:
    """One delivery about to run Git that a signal will kill."""
    env: tuple
    run: Callable[[], Any]
    retry: Callable[[tuple], Any]  # What the next owner does without a drain.
    harm: Callable[[tuple], Any]  # Truthy once that owner acted beside a possible helper.
    done: str = "dry-run"
    turns: tuple = ()  # Agents that still have to run after the drain.
    submissions: int = 1
    job: str = JOB
    recorder: str = "_record_failure"
    advance: str = ""  # The marker saved before this Git ran, if any.

    def submit(self, env):
        return env[-1].submit("demo", int(self.job.rsplit("-", 1)[1]), env[2])


def published_repair(request, expire):  # noqa: F811
    env = request.getfixturevalue("delivery")
    publish(env)
    scm, agents = env[2:4]
    scm.findings = [finding(env)]
    repair(env)
    pushes = scm.pushes
    agents.hooks["diff_reviewer"] = lambda ws: expire("status", code=-9) if len(agents.calls) == 7 else None
    return Case(env, lambda: submit(env), lambda new: new[-1].tick("demo", scm),
                lambda new: scm.pushes > pushes, done="published", advance="delivery-gate")


def gitlab_published_repair(request, expire):  # noqa: F811
    env = request.getfixturevalue("delivery")
    project, scm = env[0].projects["demo"], env[2]
    project.scm, project.gitlab_api_url = "gitlab", API
    scm.canonical_repo = API + "/projects/42"
    scm.repo_aliases = {project.repo, scm.canonical_repo}
    scm.checkout = verified_checkout(scm, scm.checkout)
    return published_repair(request, expire)


def feedback_verifier(request, expire):  # noqa: F811
    """The verifier finished; the parent's gate runs Git before it admits the repair."""
    env = request.getfixturevalue("delivery")
    publish(env)
    scm, agents = env[2:4]
    scm.findings = [finding(env)]
    repair(env)
    calls = len(agents.calls)
    agents.hooks["diff_reviewer"] = lambda ws: expire("status", code=-9) if len(agents.calls) == calls + 1 else None
    return Case(env, lambda: submit(env), submit, lambda new: len(agents.calls) > calls + 1,
                done="published", turns=("implementer", "diff_reviewer"), advance="delivery-gate")


def enrolled(role):
    def arm(request, expire):  # noqa: F811
        env = request.getfixturevalue("delivery")
        env[0].projects["demo"].initial_max_repairs = 5
        agents, count = env[3], ROLES.index(role) + 1
        agents.hooks[role] = lambda ws: expire("status", code=-9) if len(agents.calls) == count else None
        return Case(env, lambda: submit(env), submit, lambda new: len(agents.calls) > count,
                    turns=tuple(ROLES[count:]), advance="source-check")
    return arm


def zero_budget_gate(request, expire):  # noqa: F811
    env = request.getfixturevalue("delivery")
    enable(env)
    env[3].hooks["diff_reviewer"] = lambda ws: expire("status", code=-9)
    return Case(env, lambda: submit(env), submit, lambda new: env[2].pushes, done="published",
                advance="delivery-gate")


def restart_preflight(request, expire):  # noqa: F811
    fixture = request.getfixturevalue("autofix")
    factory, scm = fixture[0], fixture[2]
    stopped, path, clones = replacing(fixture, request.getfixturevalue("monkeypatch"))
    inode = path.stat().st_ino
    expire("status", code=-9, when=lambda cwd: cwd == path)
    env = (factory.c.config, factory.store, scm, fixture[3], factory.c)
    # The restarted delivery runs all four roles on the newer base. The first submission after the
    # drain finds the old base stale.
    case = Case(env, lambda: case.submit(env), lambda new: case.submit(new),
                lambda new: clones or path.stat().st_ino != inode, done="published",
                turns=tuple(ROLES), submissions=2, job=stopped["job_id"], recorder="_git_timeouts")
    return case


def review_recovery(request, expire):  # noqa: F811
    fixture = request.getfixturevalue("initial")
    factory, _, plan = blocked(fixture)
    env = fixture[0]
    env[3].replies.clear()
    expire("symbolic-ref", code=-9)
    return Case(env, lambda: factory.reconcile_review(3, "plan_reviewer", plan),
                lambda new: Delivery(new[-1], "demo", new[2]).reconcile_review(3, "plan_reviewer", plan),
                lambda new: stage(new[1], JOB, "plan_reviewer").status == "pending",
                turns=tuple(ROLES[1:]), recorder="_git_timeouts")


def recovery_gate(request, expire):  # noqa: F811
    """An attested receipt for an earlier interruption is already saved."""
    env = request.getfixturevalue("delivery")
    env[3].hooks["diff_reviewer"] = lambda ws: expire("status")
    assert submit(env)["error_code"] == "GitTimeout"
    reconcile_delivery(env)
    expire("symbolic-ref", code=-9)
    return Case(env, lambda: submit(env), submit,
                lambda new: new[1].delivery(JOB)["status"] == "dry-run", recorder="_git_timeouts")


SAVES = [published_repair, enrolled("planner"), restart_preflight, review_recovery, recovery_gate]
SAVE_IDS = ["published-repair", "enrolled-planner", "restart-preflight", "review-recovery", "recovery-gate"]


def outcome(call):
    """A result dictionary, whether the refusal was returned or raised."""
    try:
        return call() or {}
    except StageBlocked as exc:
        return {"error_code": exc.code, "error": str(exc)}


def successor(case):
    """A new owner with its own database connection."""
    env = restart(case.env)
    env[-1].executor_factory = case.env[-1].executor_factory
    return env


@pytest.mark.parametrize("arm", [*SAVES, enrolled("plan_reviewer"), gitlab_published_repair, feedback_verifier,
                                 zero_budget_gate],
                         ids=[*SAVE_IDS, "enrolled-plan-reviewer", "gitlab-published-repair",
                              "feedback-verifier", "zero-budget-gate"])
def test_signal_in_unmarked_git_needs_one_drain(request, expire, arm):  # noqa: F811
    case = arm(request, expire)
    failed = outcome(case.run)
    assert failed["error_code"] == "GitFailed" and "exit -9" in failed["error"], failed
    env = successor(case)
    agents, saved = env[3], env[1].delivery(case.job)
    calls, spent = list(agents.calls), budgets(saved)
    outcome(lambda: case.retry(env))
    assert not case.harm(env), "the next owner acted without a drain"
    assert case.submit(env)["error_code"] == DRAIN and agents.calls == calls
    marker = env[1].delivery(case.job)["git_timeout"]
    assert marker == saved["git_timeout"] and "PRIVATE" not in json.dumps(saved)
    if case.advance:
        assert pending(saved, case.advance)
    else:
        assert "pending" not in marker

    drained = reconcile_delivery(env, case.job)
    assert drained["recovery"]["git_timeout"] == marker and budgets(drained) == spent
    if arm is review_recovery:
        # The repair budget was already spent. ``submit`` archives the drain, then a new inspection continues.
        assert case.submit(env)["error_code"] == "InitialRepairBudgetExhausted" and agents.calls == calls
        factory = Delivery(env[-1], "demo", env[2])
        factory.reconcile_review(3, "plan_reviewer",
                                 {**attest(factory.reconcile_review(3, "plan_reviewer")), "no_findings": True})
    for _ in range(case.submissions):
        result = case.submit(env)
    assert result["status"] == case.done, result
    assert agents.calls == calls + list(case.turns)
    if arm is feedback_verifier:
        assert spent[0] == 0 and budgets(result)[0] == 1  # The one repair it had not admitted yet.
    elif arm is not restart_preflight:  # Its new base starts a new delivery record.
        assert budgets(result) == spent
    if arm is gitlab_published_repair:
        assert result["checkout_source"] == saved["checkout_source"]
        assert result["checkout_source"]["destination"] == env[2].canonical_repo
    env[1].close()


# --- Evidence identity. ---

def test_new_signal_voids_earlier_attestations(delivery, expire, monkeypatch):  # noqa: F811
    """One manifest is applied and archived, one is attested but not applied: neither covers a new signal."""
    delivery[3].hooks["diff_reviewer"] = lambda ws: expire("status", code=-9)
    submit(delivery)
    store = delivery[1]
    first = store.delivery(JOB)["git_timeout"]
    factory = Delivery(delivery[-1], "demo", delivery[2])
    applied = attest(factory.reconcile_interrupted(JOB))
    factory.reconcile_interrupted(JOB, applied)
    expire("symbolic-ref", code=-9)  # The recovery gate's fingerprint.
    assert outcome(lambda: submit(delivery))["error_code"] == "GitFailed"
    second = store.delivery(JOB)["git_timeout"]
    unapplied = attest(factory.reconcile_interrupted(JOB))

    def leased_poll(self, issue, data):
        # Stands in for legacy Autofix polling, which reads the checkout under the lease.
        if self.store.db.execute("SELECT 1 FROM leases").fetchone():
            self._head(Path(data["workspace"]))
        return False
    monkeypatch.setattr(Delivery, "_legacy_poll", leased_poll)
    expire("rev-parse", code=-9)
    assert outcome(lambda: submit(delivery))["error_code"] == "GitFailed"
    third = store.delivery(JOB)["git_timeout"]
    assert len({first["run_id"], second["run_id"], third["run_id"]}) == 3
    assert third["superseded"] == [second]
    for manifest in (applied, unapplied):
        with pytest.raises(ConfigError, match="manifest changed"):
            factory.reconcile_interrupted(JOB, manifest)
    assert submit(delivery)["error_code"] == DRAIN
    reconcile_delivery(delivery)
    result = submit(delivery)
    assert result["status"] == "dry-run" and delivery[3].calls == ROLES
    assert [entry["git_timeout"] for entry in result["recoveries"]] == [first, third]


@pytest.fixture
def opened(delivery, monkeypatch):  # noqa: F811
    """The pending markers saved before Git ran, by operation."""
    store, markers = delivery[1], {}
    save = store.save_delivery

    def record(job, data, **kwargs):
        if pending(data):
            markers[data["git_timeout"]["operation"]] = dict(data["git_timeout"])
        return save(job, data, **kwargs)
    monkeypatch.setattr(store, "save_delivery", record)
    return markers


@MODES
@pytest.mark.parametrize("window", ["stage-baseline", "post-author"])
def test_signal_in_a_marked_window_keeps_its_exact_pending_marker(delivery, expire, opened, window, mode):  # noqa: F811
    """Historical baseline recovery accepts only the run ID saved before that Git."""
    if window == "stage-baseline":
        prepare_reset(delivery, mode)
        fail_once(delivery, lambda ws: expire("reset", code=-9))
    else:
        delivery[0].projects["demo"].initial_max_repairs = 5 if mode == "enrolled" else 0
        delivery[3].hooks["implementer"] = lambda ws: expire("add", code=-9)
    failed = submit(delivery)
    assert failed["error_code"] == "GitFailed", failed
    assert delivery[1].delivery(JOB)["git_timeout"] == opened[window]
    assert failed["interrupted_items"] == [
        {"git": True, "run_id": opened[window]["run_id"], "operation": window}]
    assert submit(delivery)["error_code"] == DRAIN
    reconcile_delivery(delivery)
    finish(delivery, implementers=2 if window == "stage-baseline" else 1)


def test_signal_escaping_a_marked_install_keeps_its_exact_pending_marker(delivery, expire, opened):  # noqa: F811
    expire("status", code=-9, when=lambda cwd: "checkout-install" in opened)
    assert outcome(lambda: submit(delivery))["error_code"] == "GitFailed"
    assert delivery[1].delivery(JOB)["git_timeout"] == opened["checkout-install"]


# --- Scope: what still needs no drain of the delivery checkout. ---

@pytest.mark.parametrize("code", [1, 128, 137])
def test_ordinary_git_exit_still_needs_no_drain(delivery, expire, code):  # noqa: F811
    """137 is an ordinary positive exit here: a shell reported a signal, Git itself was not killed."""
    delivery[3].hooks["diff_reviewer"] = lambda ws: expire("status", code=code)
    failed = submit(delivery)
    assert failed["error_code"] == "GitFailed" and "git_timeout" not in failed, failed
    assert submit(delivery)["status"] == "dry-run" and delivery[3].calls == ROLES


@pytest.mark.parametrize("operation", ["bundle", "push"])
def test_only_delivery_checkout_git_during_push_needs_a_drain(delivery, expire, tmp_path, operation):  # noqa: F811
    from oh_factory.scm import GitRemote
    enable(delivery)
    scm, bare = delivery[2], tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(bare))
    publisher = GitRemote()
    publisher.remote, publisher.agent_env, publisher._git_env = str(bare), None, lambda: None
    scm.push = publisher.push
    expire(operation, code=-9)
    failed = submit(delivery)
    assert failed["error_code"] == "GitFailed", failed
    assert ("git_timeout" in failed) == (operation == "bundle")  # Only bundling reads the delivery checkout.
    del scm.push
    if operation == "bundle":
        assert submit(delivery)["error_code"] == DRAIN and scm.pushes == 0
        reconcile_delivery(delivery)
    assert submit(delivery)["status"] == "published" and scm.pushes == 1


def test_signal_in_a_fresh_clone_retries_in_a_new_directory(delivery, expire):  # noqa: F811
    expire("switch", code=-9)
    failed = submit(delivery)
    assert failed["error_code"] == "GitFailed" and "git_timeout" not in failed
    abandoned, = Path(failed["workspace"]).parent.glob("*-checkout-*")
    assert submit(delivery)["status"] == "dry-run" and abandoned.is_dir()


def test_signal_during_running_checks_keeps_one_check_item(delivery, expire, monkeypatch):  # noqa: F811
    environment = delivery[-1].check_environment

    def arm(project):
        expire("rev-parse", code=-9)  # The next Git call reads HEAD after the checks finish.
        return environment(project)
    monkeypatch.setattr(delivery[-1], "check_environment", arm)
    failed = submit(delivery)
    assert failed["error_code"] == "GitFailed" and "git_timeout" not in failed
    item, = failed["interrupted_items"]
    assert item["checks"] and item["run_id"] == failed["checks"]["run_id"]


def test_signal_after_a_lost_lease_writes_nothing(delivery, expire):  # noqa: F811
    store = delivery[1]

    def lose(workspace):
        expire("status", code=-9)
        with store.db:
            store.db.execute("UPDATE leases SET owner='successor'")
    delivery[3].hooks["diff_reviewer"] = lose
    assert outcome(lambda: submit(delivery))["error_code"] == "LeaseLost"
    assert "git_timeout" not in store.delivery(JOB)


# --- The first marker save fails or is not confirmed. ---

def durable(cfg):
    """All evidence tables, through a connection the coordinator never used."""
    db = sqlite3.connect(f"file:{cfg.state_db}?mode=ro", uri=True)
    try:
        state = {table: sorted(map(repr, db.execute(f"SELECT * FROM {table}")))
                 for table in ("stages", "stage_events", "attempts", "stage_baselines")}
        return state, {job: json.loads(data) for job, data in db.execute("SELECT job_id,data FROM deliveries")}
    finally:
        db.close()


def without_failure_fields(data):
    """Drop what _record_failure writes with the marker; receipts, budgets and recoveries remain."""
    data = json.loads(json.dumps(data))
    for entry in (data, *data.get("repairs", [])[-1:]):
        for key in ("status", "error", "error_code"):
            entry.pop(key, None)
    for key in ("git_timeout", "interrupted_items", "interrupted_error", "updated_at"):
        data.pop(key, None)
    data.get("initial_repair", {}).pop("drain_required", None)
    return data


def break_marker_save(monkeypatch, case, fault):
    """Break the first save a recorder makes, or the ownership read before it."""
    cfg, store = case.env[:2]
    seen, save, check = {}, store.save_delivery, Lease.check

    def recording():
        caller = sys._getframe(2).f_code.co_name
        if seen or caller not in ("_record_failure", "_git_timeouts"):
            return False
        seen.update(recorder=caller, before=durable(cfg))
        return True

    def saving(job, data, **kwargs):
        if fault == "failed-owner-read" or not recording():
            return save(job, data, **kwargs)
        if fault == "rollback":  # SQLite undoes the update that carries the marker.
            store.db.execute("CREATE TEMP TRIGGER undo AFTER UPDATE ON deliveries "
                             "BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END")
        save(job, data, **kwargs)
        raise sqlite3.OperationalError("fixture lost acknowledgement")

    def checking(lease):
        if fault == "failed-owner-read" and recording():
            raise sqlite3.OperationalError("fixture read failure")
        return check(lease)
    monkeypatch.setattr(store, "save_delivery", saving)
    monkeypatch.setattr(Lease, "check", checking)
    return seen


def lose_marker_save(monkeypatch, case, fault):
    """Run until the save breaks; return the delivery saved before and after it."""
    seen = break_marker_save(monkeypatch, case, fault)
    recorded = case.recorder == "_record_failure"
    with pytest.raises(StateReconciliationError if recorded else sqlite3.Error) as raised:
        case.run()
    assert seen["recorder"] == case.recorder
    assert ("exit -9" in str(raised.value)) == recorded
    shown = "".join(traceback.format_exception(raised.value))
    assert "exit -9" in shown and "PRIVATE" not in shown
    (tables, before), (tables_after, after) = seen["before"], durable(case.env[0])
    assert tables_after == tables
    assert without_failure_fields(after[case.job]) == without_failure_fields(before[case.job])
    return before[case.job], after[case.job]


SAVE_CASES = pytest.mark.parametrize("arm", SAVES, ids=SAVE_IDS)


@SAVE_CASES
def test_lost_acknowledgement_keeps_the_saved_marker(request, expire, monkeypatch, arm):  # noqa: F811
    case = arm(request, expire)
    before, after = lose_marker_save(monkeypatch, case, "lost-acknowledgement")
    marker = after["git_timeout"]
    if case.advance:
        assert pending(before, case.advance) and marker == before["git_timeout"]
    else:
        assert marker != before.get("git_timeout") and "pending" not in marker
    env = successor(case)
    calls = list(env[3].calls)
    outcome(lambda: case.retry(env))
    assert not case.harm(env) and case.submit(env)["error_code"] == DRAIN and env[3].calls == calls
    item, = Delivery(env[-1], "demo", env[2]).reconcile_interrupted(case.job)["items"]
    assert item == {"git": True, "run_id": marker["run_id"], "operation": marker["operation"]}
    env[1].close()


@SAVE_CASES
@pytest.mark.parametrize("fault", ["rollback", "failed-owner-read"])
def test_known_limitation_unsaved_marker_admits_an_unsafe_retry(request, expire, monkeypatch, arm, fault):  # noqa: F811
    """NOT a safety property: with no stored marker, only the operator can stop the next owner.

    Cases with an advance marker are the exception: that marker survives and still gates.
    """
    case = arm(request, expire)
    before, after = lose_marker_save(monkeypatch, case, fault)
    assert after == before
    env = successor(case)
    if case.advance:
        assert pending(after, case.advance)
        outcome(lambda: case.retry(env))  # ``tick`` may skip a delivery that a drain already gates.
        assert not case.harm(env) and case.submit(env)["error_code"] == DRAIN and not case.harm(env)
        env[1].close()
        return
    assert "git_timeout" not in after
    factory = Delivery(env[-1], "demo", env[2])
    manifest = factory.reconcile_interrupted(case.job)
    assert manifest["items"] == []
    with pytest.raises(ConfigError, match="expected interrupted work"):  # Nothing can be attested.
        factory.reconcile_interrupted(case.job, attest(manifest))
    outcome(lambda: case.retry(env))
    assert case.harm(env), "the limitation is gone: update the operator rule in docs/troubleshooting.md"
    env[1].close()
