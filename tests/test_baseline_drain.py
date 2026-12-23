"""Stage-baseline Git leaves a drain marker, and a failed attempt is recorded before its reset (#26)."""
import json
import os
import sqlite3
import signal
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import reconcile_delivery
from oh_factory import coordinator as coordinator_module
from oh_factory import delivery as delivery_module
from oh_factory.coordinator import Coordinator
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.lease import Lease
from oh_factory.scm import git
from oh_factory.state import StateStore
from test_delivery import delivery, submit  # noqa: F401
from test_fallback import config
from test_feedback import finding, publish, repair, restart
from test_git_drain import DRAIN, JOB, expire, helper, prepare  # noqa: F401
from test_lease_ownership import snapshot
from test_lease_recovery import attest
from test_post_author_drain import MODES, author_commits, interrupt, kill_coordinator, lock_index, pending
from test_writer_handoff import FAILURES, no_contribution, replaceable, stage

CUTS = pytest.mark.parametrize("cut", ["interrupt", "timeout"])
WINDOWS = pytest.mark.parametrize("window", [1, 2], ids=["entry", "between-attempts"])


def prepare_reset(delivery,mode):
    prepare(delivery, mode)
    replaceable(delivery, "implementer", partial_work="reset")
    delivery[3].hooks["alternate"] = lambda workspace: (workspace / "answer.txt").write_text("42\n")


def fail_once(delivery, before=lambda workspace: None):
    """The first implementer attempt proves it contributed nothing; ``before`` arms its reset."""
    agents = delivery[3]

    def hook(workspace):
        if agents.calls.count("implementer") == 1:
            before(workspace)
            raise no_contribution("transient")
    agents.hooks["implementer"] = hook


def arm(expire, argument, cut):
    expire(argument, stop=interrupt if cut == "interrupt" else lambda: None)


def cut_short(delivery, cut):
    """Run until the armed Git command is interrupted or times out; return the saved delivery."""
    if cut == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
        saved = delivery[1].delivery(JOB)
        assert pending(saved) and saved["git_timeout"]["operation"] == "stage-baseline"
        return saved
    failed = submit(delivery)
    assert failed["error_code"] == "GitTimeout" and not pending(failed), failed
    return delivery[1].delivery(JOB)


def drain(delivery):
    """The gate admits no agent until the single item is attested."""
    calls = list(delivery[3].calls)
    blocked = submit(delivery)
    assert blocked["error_code"] == DRAIN and delivery[3].calls == calls
    item, = blocked["interrupted_items"]
    assert item["git"]
    reconcile_delivery(delivery)


def finish(delivery, implementers=2):
    result = submit(delivery)
    calls = delivery[3].calls
    assert result["status"] == "dry-run", result
    assert calls.count("implementer") == implementers and calls.count("diff_reviewer") == 1
    assert result.get("initial_repair", {}).get("receipts", []) == []
    assert "git_timeout" not in result and "clean_retry" not in result.get("initial_repair", {})
    return result


def kill_git(helper, tmp_path):
    """Wait for the filter, then SIGKILL only the Git process that started it."""
    deadline = time.monotonic() + 30
    while not helper.alive() and time.monotonic() < deadline:
        time.sleep(.01)
    if helper.alive():
        os.kill(int((tmp_path / "helper" / "git").read_text()), signal.SIGKILL)


def restore_tree(helper, workspace, tmp_path):
    """What the operator does: let the filter exit, preserve its output and restore a clean tree."""
    helper.release()
    (workspace / "late.txt").rename(tmp_path / "preserved-late.txt")
    (workspace / ".git" / "index.lock").unlink(missing_ok=True)
    git(workspace, "reset", "--hard")
    assert not git(workspace, "status", "--porcelain")


@MODES
def test_killed_coordinator_leaves_a_drain_for_the_reset(delivery, helper, tmp_path, mode):
    """Only the smudge filter survives; uses no new API, so it also runs on the original source."""
    prepare_reset(delivery,mode)

    def fail(workspace):
        helper.configure(workspace, kind="smudge")
        raise no_contribution("transient")
    delivery[3].hooks["implementer"] = fail
    delivery = kill_coordinator(delivery, helper)
    _, store, scm, agents, coordinator = delivery
    kill_git(helper, tmp_path)
    deadline = time.monotonic() + 10
    while helper.git_alive() and time.monotonic() < deadline:
        time.sleep(.01)
    assert helper.alive() and not helper.git_alive()
    workspace = Path(store.delivery(JOB)["workspace"])
    (workspace / ".git" / "index.lock").unlink(missing_ok=True)
    with store.db:
        store.db.execute("UPDATE leases SET expires=0")

    agents.hooks.pop("implementer")
    assert agents.calls == []  # The dead coordinator's calls were made on its own copy.
    ticked, result = coordinator.tick("demo", scm), submit(delivery)
    assert agents.calls == [] and helper.alive() and not (workspace / "late.txt").exists()
    assert ticked["error_code"] == result["error_code"] == DRAIN

    restore_tree(helper, workspace, tmp_path)
    factory = Delivery(coordinator, "demo", scm)
    manifest = factory.reconcile_interrupted(JOB)
    item, = manifest["items"]
    assert item["git"] and item["operation"] == "stage-baseline"
    factory.reconcile_interrupted(JOB, attest(manifest))
    result = finish(delivery, implementers=1)
    assert agents.calls == ["implementer", "diff_reviewer"] and author_commits(result) == 1
    assert result["recoveries"][-1]["git_timeout"]["run_id"] == item["run_id"]
    assert [a["outcome"] for a in store.attempt_log(JOB, "implementer")].count("retry") == 1
    store.close()


@MODES
def test_reset_killed_by_a_signal_keeps_the_marker(delivery, helper, tmp_path, mode):
    prepare_reset(delivery,mode)
    fail_once(delivery, lambda workspace: helper.configure(workspace, kind="smudge"))
    watcher = threading.Thread(target=kill_git, args=(helper, tmp_path), daemon=True)
    watcher.start()
    failed = submit(delivery)
    watcher.join(30)
    assert failed["error_code"] == "GitFailed" and helper.alive() and not helper.git_alive(), failed
    marker = delivery[1].delivery(JOB)["git_timeout"]
    assert marker["pending"] and marker["operation"] == "stage-baseline"
    calls = list(delivery[3].calls)
    assert submit(delivery)["error_code"] == DRAIN and helper.alive() and delivery[3].calls == calls
    restore_tree(helper, Path(failed["workspace"]), tmp_path)
    reconcile_delivery(delivery)
    finish(delivery)


@MODES
@CUTS
@pytest.mark.parametrize("kind", ["transient", "quota"])
def test_interrupted_reset_keeps_the_retry_and_cooldown(delivery, expire, mode, cut, kind):
    prepare_reset(delivery,mode)
    cfg, store, _, agents, _ = delivery
    cfg.profiles["implementer"].num_retries = 1

    def fail(workspace):
        if agents.calls.count("implementer") == 1:
            arm(expire, "reset", cut)
        raise no_contribution(kind)
    agents.hooks["implementer"] = fail
    saved = cut_short(delivery, cut)
    outcomes = [a["outcome"] for a in store.attempt_log(JOB, "implementer")]
    assert outcomes.count("retry") == (kind == "transient") and outcomes.count("fallback") == (kind == "quota")
    if kind == "quota":
        assert store.circuit("implementer")["reason"] == "UsageLimit"
        assert stage(store, JOB, "implementer").fallback_reason.startswith("UsageLimit")
    else:
        assert not store.circuits()
    if mode == "enrolled":
        assert saved["initial_repair"]["clean_retry"] == {
            "proof_version": 1, "stage": "implementer", "attempt": 1}
    drain(delivery)
    # One retry was left; an active cooldown leaves none.
    finish(delivery, implementers=2 if kind == "transient" else 1)
    assert agents.calls.count("alternate") == 1 and stage(store, JOB, "implementer").profile == "alternate"
    assert [a["outcome"] for a in store.attempt_log(JOB, "implementer")].count("retry") == (kind == "transient")


@MODES
@pytest.mark.parametrize("argument", ["--ignored=matching", "reset", "clean"])
def test_interrupted_baseline_git_needs_a_drain(delivery, expire, mode, argument):
    prepare_reset(delivery,mode)
    if argument == "--ignored=matching":  # The first capture precedes the first attempt.
        delivery[3].hooks["plan_reviewer"] = lambda workspace: expire(argument, stop=interrupt)
        fail_once(delivery)
    else:
        fail_once(delivery, lambda workspace: expire(argument, stop=interrupt))
    cut_short(delivery, "interrupt")
    drain(delivery)
    finish(delivery)


@MODES
def test_timeout_replaces_its_own_marker(delivery, expire, monkeypatch, mode):
    prepare_reset(delivery,mode)
    fail_once(delivery, lambda workspace: expire("reset"))
    store, save, opened = delivery[1], delivery[1].save_delivery, set()

    def observe(job, data, **kwargs):
        if pending(data, "stage-baseline"):
            opened.add(data["git_timeout"]["run_id"])
        return save(job, data, **kwargs)
    monkeypatch.setattr(store, "save_delivery", observe)
    failed = submit(delivery)
    marker = store.delivery(JOB)["git_timeout"]
    assert set(marker) == {"run_id", "operation", "at"} and marker["operation"] == "reset"
    assert "dispatch" not in store.delivery(JOB).get("initial_repair", {})
    assert len(opened) == 2 and marker["run_id"] not in opened
    assert failed["interrupted_items"] == [{"git": True, "run_id": marker["run_id"], "operation": "reset"}]
    drain(delivery)
    finish(delivery)


@CUTS
def test_proof_survives_a_fallback_that_never_started(delivery, expire, monkeypatch, cut):
    prepare_reset(delivery,"enrolled")
    store, agents, coordinator = delivery[1], delivery[3], delivery[-1]
    coordinator.skip_preflight = False

    def quota(workspace):
        raise no_contribution("quota")

    def login_required(name, *unused):
        if name == "alternate":
            arm(expire, "reset", cut)  # The reset after this second candidate.
            raise StageBlocked("login required", "ACPAuthRequired")
    agents.hooks["implementer"] = quota
    monkeypatch.setattr(coordinator_module, "check_profile", login_required)
    policy = cut_short(delivery, cut)["initial_repair"]
    assert stage(store, JOB, "implementer").attempts == 1
    assert policy["clean_retry"] == {"proof_version": 1, "stage": "implementer", "attempt": 1}
    if cut == "interrupt":
        assert policy["dispatch"] == {"stage": "implementer", "after_attempt": 0}
    else:
        assert "dispatch" not in policy
    assert store.circuit("implementer")["reason"] == "UsageLimit"
    monkeypatch.setattr(coordinator_module, "check_profile", lambda *unused: None)
    drain(delivery)
    finish(delivery, implementers=1)
    assert agents.calls.count("alternate") == 1


def test_guard_never_invents_a_proof(delivery):
    """Attempts started in this dispatch, but the database holds no proof about them."""
    prepare(delivery, "enrolled")
    submit(delivery)
    store = delivery[1]
    data = store.delivery(JOB)
    dispatch = {"stage": "implementer", "after_attempt": 0}
    data["initial_repair"]["dispatch"] = dispatch
    store.save_delivery(JOB, data)
    data["initial_repair"]["clean_retry"] = {"proof_version": 1, "stage": "implementer", "attempt": 0}
    assert store.claim(JOB, "owner", 60)
    lease = SimpleNamespace(job_id=JOB, owner="owner", check=lambda: None)
    with Delivery(delivery[-1], "demo", delivery[2])._baseline_git(data, lease, "implementer"):
        during = store.delivery(JOB)
        assert pending(during) and "clean_retry" not in during["initial_repair"]
    after = store.delivery(JOB)
    assert "git_timeout" not in after and "clean_retry" not in after["initial_repair"]
    assert after["initial_repair"]["dispatch"] == dispatch


def crash_after_block(delivery, monkeypatch):
    """Die after the stage is blocked, before the delivery saves the failure."""
    store = delivery[1]
    block = store.block_run

    def stop(*args, **kwargs):
        block(*args, **kwargs)
        interrupt()
    with monkeypatch.context() as patch:
        patch.setattr(store, "block_run", stop)
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
    assert stage(store, JOB, "implementer").status == "blocked"


@pytest.mark.parametrize("refused", [False, True], ids=["timeout", "refusal"])
def test_entry_crash_after_blocking_the_stage_resumes(delivery, expire, monkeypatch, refused):
    prepare_reset(delivery,"enrolled")
    residue = []

    def leave_ignored(workspace):
        # Only the baseline capture inspects ignored files, so it is the step that refuses.
        with (workspace / ".git" / "info" / "exclude").open("a") as excludes:
            excludes.write("\nignored.txt\n")
        residue.append(workspace / "ignored.txt")
        residue[0].write_text("residue")
    delivery[3].hooks["plan_reviewer"] = (
        leave_ignored if refused else lambda workspace: expire("--ignored=matching"))
    crash_after_block(delivery, monkeypatch)
    saved = delivery[1].delivery(JOB)
    assert pending(saved) == (not refused) and "implementer" not in delivery[3].calls
    assert saved["initial_repair"]["clean_retry"] == {"proof_version": 1, "stage": "implementer", "attempt": 0}
    if refused:
        residue[0].unlink()
    else:
        drain(delivery)
    finish(delivery, implementers=1)


@pytest.mark.parametrize("refused", [False, True], ids=["timeout", "locked-index"])
def test_crash_after_blocking_between_attempts_resumes(delivery, expire, monkeypatch, refused):
    prepare_reset(delivery, "enrolled")
    fail_once(delivery, lock_index if refused else lambda workspace: expire("reset"))
    crash_after_block(delivery, monkeypatch)
    delivery = restart(delivery)
    saved = delivery[1].delivery(JOB)
    policy = saved["initial_repair"]
    assert "dispatch" not in policy
    assert policy["clean_retry"] == {"proof_version": 1, "stage": "implementer", "attempt": 1}
    workspace = Path(saved["workspace"])
    if refused:
        assert delivery[1].interrupted_items(JOB) == []
        (workspace / ".git" / "index.lock").unlink()
    else:
        assert pending(saved, "stage-baseline")
        drain(delivery)
        calls = list(delivery[3].calls)
        extra = workspace / "late.txt"
        extra.touch()
        assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls
        extra.unlink()
    finish(delivery)


@pytest.mark.parametrize("case", ["exact", "replacement", "markerless", "stale", "epoch", "malformed", "infinite", "stalled"])
def test_historical_block_requires_current_baseline_and_proof(delivery, expire, monkeypatch, case):
    prepare_reset(delivery, "enrolled")
    fail_once(delivery, lambda workspace: expire("reset"))
    crash_after_block(delivery, monkeypatch)
    store = delivery[1]
    saved = store.delivery(JOB)
    policy = saved["initial_repair"]
    policy["dispatch"] = {"stage": "implementer", "after_attempt": 0}
    if case == "replacement":
        saved["git_timeout"] = {"operation": "reset", "run_id": "new", "at": time.time(),
                                "superseded": [saved["git_timeout"]]}
    elif case == "markerless":
        saved.pop("git_timeout")
    elif case == "stale":
        policy["clean_retry"]["attempt"] = 0
    elif case in ("epoch", "malformed", "infinite", "stalled"):
        detail = {
            "epoch": json.dumps({"profile": "implementer", "not_before": 0, "initial_revision": 1}),
            "malformed": "{",
            "infinite": '{"profile": "implementer", "not_before": 1e999}',
            "stalled": '{"profile": "implementer", "not_before": 1e100}',
        }[case]
        with store.db:
            store.db.execute("UPDATE attempts SET detail=? WHERE outcome='retry'", (detail,))
    store.save_delivery(JOB, saved)
    delivery = restart(delivery)
    if case != "markerless":
        drain(delivery)
        recovered = delivery[1].delivery(JOB)
        assert recovered["recovery"]["git_timeout"] == saved["git_timeout"]
        assert recovered["initial_repair"]["clean_retry"] == policy["clean_retry"]
        if case != "exact":
            assert recovered["initial_repair"]["dispatch"] == policy["dispatch"]
    if case == "exact":
        finish(delivery)
    else:
        calls = list(delivery[3].calls)
        assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls
        assert delivery[1].delivery(JOB)["initial_repair"]["dispatch"] == policy["dispatch"]


@pytest.mark.parametrize("case", [
    "infinite", "stalled", "malformed", "deeply-nested", "missing-profile", "other-revision", "valid",
])
def test_historical_fallback_checks_earlier_retry(delivery, expire, monkeypatch, case):
    prepare_reset(delivery, "enrolled")
    cfg, store, _, agents, _ = delivery
    cfg.profiles["implementer"].num_retries = 1

    def fail(workspace):
        if agents.calls.count("implementer") == 2:
            expire("reset")
        raise no_contribution("transient")

    agents.hooks["implementer"] = fail
    crash_after_block(delivery, monkeypatch)
    saved = store.delivery(JOB)
    policy = saved["initial_repair"]
    assert pending(saved, "stage-baseline")
    assert policy["clean_retry"]["attempt"] == 2
    assert [(a["attempt"], a["outcome"]) for a in store.attempt_log(JOB, "implementer")
            if a["outcome"] in ("retry", "fallback")] == [(1, "retry"), (2, "fallback")]
    policy["dispatch"] = {"stage": "implementer", "after_attempt": 0}
    store.save_delivery(JOB, saved)
    if case != "valid":
        depth = 10_000
        detail = {
            "infinite": '{"profile": "implementer", "not_before": 1e999}',
            "stalled": '{"profile": "implementer", "not_before": 1e100}',
            "malformed": "{",
            "deeply-nested": '{"profile": "implementer", "not_before": ' + "[" * depth + "0" + "]" * depth + "}",
            "missing-profile": '{"not_before": 0}',
            "other-revision": '{"profile": "implementer", "initial_revision": 1, "not_before": 1e999}',
        }[case]
        with store.db:
            store.db.execute("UPDATE attempts SET detail=? WHERE job_id=? AND stage='implementer'"
                             " AND attempt=1 AND outcome='retry'", (detail, JOB))

    delivery = restart(delivery)
    drain(delivery)
    recovered = delivery[1].delivery(JOB)
    assert recovered["recovery"]["git_timeout"] == saved["git_timeout"]
    if case in ("valid", "other-revision"):
        assert "dispatch" not in recovered["initial_repair"]
    else:
        assert recovered["initial_repair"]["dispatch"] == policy["dispatch"]


@MODES
def test_crash_before_failure_recording_keeps_the_pending_marker(delivery, expire, monkeypatch, mode):
    prepare_reset(delivery,mode)
    fail_once(delivery, lambda workspace: expire("reset"))
    with monkeypatch.context() as patch:
        patch.setattr(Delivery, "_record_failure", lambda *args: interrupt())
        cut_short(delivery, "interrupt")
    drain(delivery)
    finish(delivery)


@MODES
@WINDOWS
@pytest.mark.parametrize("committed", [False, True])
def test_failed_opening_save_runs_no_git(delivery, monkeypatch, mode, window, committed):
    prepare_reset(delivery,mode)
    fail_once(delivery)
    store, save, run = delivery[1], delivery[1].save_delivery, subprocess.run
    opened, refused, commands = [], [], []

    def fail_open(job, data, **kwargs):
        if pending(data, "stage-baseline"):
            opened.append(data["git_timeout"]["run_id"])
            if len(opened) == window:
                if committed:
                    save(job, data, **kwargs)
                refused.append(True)
                raise OSError("fixture disk is full")
        return save(job, data, **kwargs)

    def observe(command, *args, **kwargs):
        if refused:
            commands.append(command)
        return run(command, *args, **kwargs)
    monkeypatch.setattr(store, "save_delivery", fail_open)
    monkeypatch.setattr(subprocess, "run", observe)
    if mode == "enrolled":
        with pytest.raises(StateReconciliationError):
            submit(delivery)
        assert refused and commands == []
        delivery = restart(delivery)
        saved = delivery[1].delivery(JOB)
        assert pending(saved) == committed
        if committed:
            assert saved["git_timeout"]["run_id"] == opened[-1]
            drain(delivery)
    else:
        failed = submit(delivery)
        assert failed["error_code"] == "OSError" and refused and commands == []
        assert "git_timeout" not in failed and "git_timeout" not in store.delivery(JOB)
    finish(delivery)


@MODES
@WINDOWS
@pytest.mark.parametrize("committed", [False, True])
def test_failed_clearing_save_keeps_the_marker(delivery, monkeypatch, mode, window, committed):
    prepare_reset(delivery,mode)
    fail_once(delivery)
    store, save, opened, failures = delivery[1], delivery[1].save_delivery, [], []

    def fail_clear(job, data, **kwargs):
        if pending(data, "stage-baseline"):
            opened.append(data["git_timeout"]["run_id"])
        elif len(opened) == window and not failures:
            failures.append(True)
            if committed:
                save(job, data, **kwargs)
            raise OSError("fixture disk is full")
        return save(job, data, **kwargs)
    monkeypatch.setattr(store, "save_delivery", fail_clear)
    failed = submit(delivery)
    assert failed["error_code"] == "OSError" and failures
    marker = store.delivery(JOB)["git_timeout"]
    assert marker["pending"] and marker["run_id"] == opened[window - 1]
    drain(delivery)
    finish(delivery)


@MODES
@WINDOWS
@pytest.mark.parametrize("loss", ["successor", "heartbeat"])
def test_lost_lease_never_clears_the_marker(delivery, monkeypatch, mode, window, loss):
    prepare_reset(delivery,mode)
    fail_once(delivery)
    store, save, leases, opened, saved = delivery[1], delivery[1].save_delivery, [], [], []

    class ObservedLease(Lease):
        def __enter__(self):
            leases.append(self)
            return super().__enter__()

    def lose(job, data, **kwargs):
        save(job, data, **kwargs)
        if pending(data, "stage-baseline"):
            opened.append(True)
            if len(opened) == window and not saved:
                if loss == "successor":
                    with store.db:
                        store.db.execute("UPDATE leases SET expires=0")
                    assert store.claim(JOB, "successor", 3600)
                else:
                    leases[-1].lost.set()  # The heartbeat failed, although the row still looks owned.
                saved.append(snapshot(store))
    monkeypatch.setattr(delivery_module, "Lease", ObservedLease)
    monkeypatch.setattr(store, "save_delivery", lose)
    with pytest.raises(StageBlocked) as lost:
        submit(delivery)
    assert lost.value.code == "LeaseLost" and saved and pending(store.delivery(JOB))
    calls = list(delivery[3].calls)
    if loss == "successor":
        assert snapshot(store) == saved[0]  # The former owner wrote nothing.
        store.release(JOB, "successor")
    assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls


@MODES
def test_refused_reset_keeps_its_record_and_needs_no_drain(delivery, mode):
    prepare_reset(delivery,mode)
    fail_once(delivery, lock_index)
    store, agents = delivery[1], delivery[3]
    failed = submit(delivery)  # A real `git reset` refuses the locked index.
    assert failed["error_code"] == "GitFailed", failed
    assert "git_timeout" not in store.delivery(JOB) and "interrupted_items" not in failed
    assert [a["outcome"] for a in store.attempt_log(JOB, "implementer")].count("retry") == 1
    calls = list(agents.calls)
    assert submit(delivery)["error_code"] == "GitFailed" and agents.calls == calls
    (Path(failed["workspace"]) / ".git" / "index.lock").unlink()
    finish(delivery)


@pytest.mark.parametrize("argument", ["--ignored=matching", "reset"])
def test_feedback_verifier_marks_its_parent_delivery(delivery, expire, argument):
    publish(delivery)
    _, store, scm, agents, coordinator = delivery
    scm.findings = [finding(delivery)]
    child = f"{JOB}:feedback:{scm.findings[0].key}"
    repair(delivery)
    replaceable(delivery, "diff_reviewer", partial_work="reset")
    if argument == "reset":
        def fail(workspace):
            expire("reset", stop=interrupt)
            raise no_contribution("transient")
        agents.hooks["diff_reviewer"] = fail
    else:
        expire(argument, stop=interrupt)
    cut_short(delivery, "interrupt")
    agents.hooks.pop("diff_reviewer", None)
    assert store.delivery(child) is None and stage(store, child, "diff_reviewer").status == "pending"
    calls, pushes = list(agents.calls), scm.pushes
    assert coordinator.tick("demo", scm)["error_code"] == DRAIN
    drain(delivery)
    assert agents.calls == calls and scm.pushes == pushes
    result = submit(delivery)
    assert result["status"] == "published" and len(result["repairs"]) == 1, result
    assert agents.calls == calls + ["diff_reviewer", "implementer", "diff_reviewer"]
    assert scm.pushes == pushes + 1


@pytest.mark.parametrize("kind", ["transient", "quota"])
def test_manual_job_records_the_attempt_before_a_failed_reset(tmp_path, expire, kind):
    workspace = tmp_path / "manual"
    workspace.mkdir()
    git(workspace, "init")
    git(workspace, "config", "user.name", "Fixture")
    git(workspace, "config", "user.email", "fixture@example.invalid")
    (workspace / "README").write_text("Base\n")
    git(workspace, "add", ".")
    git(workspace, "commit", "-m", "Base")
    cfg = config(tmp_path)
    cfg.projects["demo"].workspace = str(workspace)
    cfg.profiles["primary"].partial_work = "reset"
    calls = []

    def factory(name, *unused):
        def run_stage(*args):
            calls.append(name)
            expire("reset")
            raise FAILURES[kind]()
        return SimpleNamespace(run_stage=run_stage)
    store = StateStore(cfg.state_db)
    row, = Coordinator(cfg, store, factory, skip_preflight=True).run_job("demo", "manual", "task")
    assert row.status == "blocked" and row.error_code == "GitTimeout" and calls == ["primary"]
    outcomes = [a["outcome"] for a in store.attempt_log("manual", "implement")]
    assert ("retry" if kind == "transient" else "fallback") in outcomes
    assert bool(store.circuit("primary")) == (kind == "quota")
    assert store.db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
    store.close()


@pytest.mark.parametrize("kind", ["transient", "quota"])
def test_crash_after_attempt_record_before_marker_needs_no_drain(delivery, monkeypatch, kind):
    """The retry record is durable even when no reset or marker save has started."""
    prepare_reset(delivery, "enrolled")
    cfg, store, _, agents, _ = delivery
    cfg.profiles["implementer"].num_retries = 1

    def fail(workspace):
        raise no_contribution(kind)
    agents.hooks["implementer"] = fail
    save, opened = store.save_delivery, []

    def crash_before_open(job, data, **kwargs):
        if pending(data) and data["git_timeout"]["operation"] == "stage-baseline":
            opened.append(True)
            if len(opened) == 2:
                interrupt()
        return save(job, data, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(store, "save_delivery", crash_before_open)
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
    saved = store.delivery(JOB)
    assert "git_timeout" not in saved and store.interrupted_items(JOB) == []
    assert saved["initial_repair"]["clean_retry"] == {
        "proof_version": 1, "stage": "implementer", "attempt": 1}
    assert bool(store.circuit("implementer")) == (kind == "quota")
    finish(delivery, implementers=2 if kind == "transient" else 1)
    assert agents.calls.count("alternate") == 1


def test_published_repair_baseline_drain_spends_no_resume_attempt(delivery, expire):
    prepare_reset(delivery, "published")
    calls_before = delivery[3].calls.count("implementer")

    def fail(workspace):
        expire("reset", stop=interrupt)
        raise no_contribution("transient")
    delivery[3].hooks["implementer"] = fail
    saved = cut_short(delivery, "interrupt")
    attempts = [entry.get("resume_attempts") for entry in saved["repairs"]]
    calls = list(delivery[3].calls)
    for _ in range(2):
        ticked = delivery[-1].tick("demo", delivery[2])
        assert ticked is None or ticked["error_code"] == DRAIN
        assert [entry.get("resume_attempts") for entry in delivery[1].delivery(JOB)["repairs"]] == attempts
        assert delivery[3].calls == calls
    delivery[3].hooks["implementer"] = lambda workspace: (workspace / "README").write_text("Repaired\n")
    drain(delivery)
    result = submit(delivery)
    assert result["status"] == "published", result
    assert delivery[3].calls.count("implementer") == calls_before + 2


def recovery_snapshot(store):
    # A fresh coordinator also records environment redactions.
    return {key: rows for key, rows in snapshot(store).items()
            if key in {"deliveries", "stages", "stage_events", "attempts", "runs", "profile_circuits"}}


@pytest.mark.parametrize("boundary", ["log_attempt", "fallback", "block_run", "terminal"])
@pytest.mark.parametrize("committed", [False, True])
def test_uncertain_write_preserves_actual_transaction(delivery, expire, monkeypatch, boundary, committed):
    prepare_reset(delivery, "enrolled")
    cfg, store, _, agents, coordinator = delivery
    cfg.profiles["implementer"].retry_backoff = 60
    resets, expected = [], []
    monkeypatch.setattr(coordinator, "_wait", lambda *args: pytest.fail("unexpected retry wait"))

    def fail(workspace):
        expire("reset", stop=lambda: resets.append(True))
        raise no_contribution("quota" if boundary == "fallback" else "transient")
    agents.hooks["implementer"] = fail
    method = "save_delivery" if boundary == "terminal" else boundary
    original = getattr(store, method)

    def uncertain(*args, **kwargs):
        if boundary == "terminal" and args[1].get("error_code") != "GitTimeout":
            return original(*args, **kwargs)
        if not committed:
            expected.append(recovery_snapshot(store))
            # Abort after the delivery update, rolling back the earlier writes too.
            store.db.execute("CREATE TEMP TRIGGER abort_save AFTER UPDATE ON deliveries "
                             "BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END")
            return original(*args, **kwargs)
        original(*args, **kwargs)
        expected.append(recovery_snapshot(store))
        raise sqlite3.OperationalError("lost acknowledgement")

    monkeypatch.setattr(store, method, uncertain)
    error = sqlite3.DatabaseError if boundary == "terminal" else StateReconciliationError
    with pytest.raises(error):
        submit(delivery)
    delivery = restart(delivery)
    store = delivery[1]
    assert expected == [recovery_snapshot(store)]
    saved = store.delivery(JOB)
    policy = saved["initial_repair"]
    blocked = boundary == "terminal" or boundary == "block_run" and committed
    assert stage(store, JOB, "implementer").status == ("blocked" if blocked else "pending")
    assert ("dispatch" not in policy) == blocked
    assert agents.calls.count("implementer") == 1
    reset = boundary in ("block_run", "terminal")
    assert len(resets) == int(reset)
    if reset:
        assert pending(saved, "stage-baseline") == (boundary != "terminal" or not committed)
        if boundary == "terminal" and committed:
            assert saved["git_timeout"]["operation"] == "reset"
    else:
        assert "git_timeout" not in saved
    assert (policy.get("clean_retry", {}).get("attempt") == 1) == (reset or committed)
    assert bool(store.circuit("implementer")) == (boundary == "fallback" and committed)
    retries = [json.loads(a["detail"]) for a in store.attempt_log(JOB, "implementer") if a["outcome"] == "retry"]
    assert [r["backoff"] for r in retries] == ([60] if reset or boundary == "log_attempt" and committed else [])


@pytest.mark.parametrize("boundary", ["pre-block", "post-block", "reload"])
def test_transient_read_failure_never_saves_stale_delivery(delivery, expire, monkeypatch, boundary):
    prepare_reset(delivery, "enrolled")
    store = delivery[1]
    expected, writes = [], []
    check, load, save, block = Lease.check, store.delivery, store.save_delivery, store.block_run

    def arm_fault():
        def fail_once(*args, **kwargs):
            monkeypatch.setattr(target, method, original)
            expected.append(recovery_snapshot(store))
            raise sqlite3.OperationalError("transient read failure")
        target, method, original = (store, "delivery", load) if boundary == "reload" else (Lease, "check", check)
        monkeypatch.setattr(target, method, fail_once)

    def after_block(*args, **kwargs):
        block(*args, **kwargs)
        arm_fault()

    def observe(*args, **kwargs):
        if expected:
            writes.append(True)
        return save(*args, **kwargs)

    monkeypatch.setattr(store, "save_delivery", observe)
    if boundary != "pre-block":
        monkeypatch.setattr(store, "block_run", after_block)
    fail_once(delivery, lambda workspace: expire("reset", stop=arm_fault if boundary == "pre-block" else lambda: None))
    with pytest.raises(StateReconciliationError):
        submit(delivery)
    store = restart(delivery)[1]
    assert not writes and expected == [recovery_snapshot(store)]
    saved = store.delivery(JOB)
    assert pending(saved, "stage-baseline")
    assert ("dispatch" in saved["initial_repair"]) == (boundary == "pre-block")
    assert saved["initial_repair"]["clean_retry"]["attempt"] == 1


def test_block_refusal_is_authoritative(delivery, expire, monkeypatch):
    prepare_reset(delivery, "enrolled")
    fail_once(delivery, lambda workspace: expire("reset"))
    store = delivery[1]
    block = store.block_run

    def missing_history(*args, **kwargs):
        with store.db:
            store.db.execute("DELETE FROM attempts WHERE outcome='retry'")
        block(*args, **kwargs)
    monkeypatch.setattr(store, "block_run", missing_history)
    saved = cut_short(delivery, "timeout")
    assert saved["initial_repair"]["dispatch"] == {"stage": "implementer", "after_attempt": 0}
    drain(delivery)
    assert submit(delivery)["error_code"] == DRAIN


def test_reviewer_reset_keeps_completed_author_intent(delivery, expire):
    prepare(delivery, "enrolled")
    replaceable(delivery, "diff_reviewer", partial_work="reset")
    agents = delivery[3]

    def fail(workspace):
        expire("reset")
        raise no_contribution("transient")
    agents.hooks["diff_reviewer"] = fail
    saved = cut_short(delivery, "timeout")
    policy = saved["initial_repair"]
    assert "dispatch" not in policy
    assert policy["commit_intent"]["evidence"] == stage(delivery[1], JOB, "implementer").evidence_id
    agents.hooks.clear()
    delivery = restart(delivery)
    drain(delivery)
    result = submit(delivery)
    assert result["status"] == "dry-run" and author_commits(result) == 1
    assert result["initial_repair"]["commit_intent"] == policy["commit_intent"]
    assert agents.calls.count("implementer") == 1 and agents.calls.count("diff_reviewer") == 2
