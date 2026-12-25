"""A local Git timeout needs an attested drain: killing Git does not stop its filters (#26)."""
import copy
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import reconcile_delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import ConfigError, StageBlocked
from oh_factory.scm import GitRemote, git
from test_autofix import autofix
from test_autofix_recovery import advance_fixture_base, reopen, reviewed_auth_failure
from test_delivery import delivery, enable, new_head, submit
from test_feedback import finding, publish, restart
from test_initial_repair import initial
from test_lease_ownership import snapshot
from test_lease_recovery import attest
from test_review_recovery import blocked
from test_writer_handoff import replaceable, stage

JOB = "demo:issue-3"
DRAIN = "WorkspaceDrainRequired"

# The first run waits, writes late, then acts as `cat` for a Git that is still alive; later runs only
# act as `cat`. `exec` makes Git the parent process. The deadline bounds an aborted test.
FILTER = """
import os, sys, time
from pathlib import Path
state = Path(sys.argv[1])
data = sys.stdin.buffer.read()
try:
    pid = (state / "pid").open("x")
except FileExistsError:
    sys.stdout.buffer.write(data)
else:
    with pid:
        (state / "git").write_text(str(os.getppid()))
        pid.write(str(os.getpid()))
    deadline = time.monotonic() + 60
    while not (state / "release").exists() and time.monotonic() < deadline:
        time.sleep(.01)
    Path("late.txt").write_text("late write")
    sys.stdout.buffer.write(data)
"""


def running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # A container without an init reaper can keep the exited orphan as a zombie.
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return not Path("/proc/self").exists()


@pytest.fixture
def helper(delivery, tmp_path, monkeypatch):
    """The implementer configures a real clean or smudge filter that outlives its Git parent."""
    state, script = tmp_path / "helper", tmp_path / "filter.py"
    state.mkdir()
    script.write_text(FILTER)
    pid_file, git_file, run = state / "pid", state / "git", subprocess.run

    def configure(workspace, content="Edit\n", kind="clean"):
        (workspace / "README").write_text(content)  # Same size as Base, so status must run the filter.
        os.utime(workspace / "README", (1, 1))
        # Closing stderr releases the pipe subprocess.run reads; stdout is Git's private pipe.
        command = shlex.join([sys.executable, "-I", "-S", str(script), str(state)])
        git(workspace, "config", f"filter.slow.{kind}", f"exec {command} 2>/dev/null")
        attributes = workspace / ".git" / "info" / "attributes"
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text("README filter=slow\n")

    def shorten(operation):
        def shortened(command, *args, **kwargs):
            if operation in command and not pid_file.exists():
                kwargs["timeout"] = 3
            return run(command, *args, **kwargs)
        monkeypatch.setattr(subprocess, "run", shortened)

    def arm(operation):
        delivery[3].hooks["implementer"] = configure
        shorten(operation)

    def live(path):
        pid = path.read_text() if path.exists() else ""
        return bool(pid) and running(int(pid))

    def alive():
        return live(pid_file)

    def git_alive():
        return live(git_file)

    def release():
        """Let the filter finish, then wait for both it and the Git process that started it."""
        (state / "release").touch()
        deadline = time.monotonic() + 10
        while (alive() or git_alive()) and time.monotonic() < deadline:
            time.sleep(.01)
        stuck = [path for path in (pid_file, git_file) if live(path)]
        killed = []
        for path in stuck:
            try:
                os.kill(int(path.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                continue
            killed.append(path)
        if killed:
            deadline = time.monotonic() + 5
            while any(live(path) for path in killed) and time.monotonic() < deadline:
                time.sleep(.01)
            pytest.fail("fixture Git or its filter did not exit after release")

    try:
        yield SimpleNamespace(arm=arm, configure=configure, shorten=shorten, alive=alive,
                              git_alive=git_alive, release=release)
    finally:
        release()


@pytest.mark.parametrize("already_exited", [True, False])
def test_filter_release_exit_race(helper, tmp_path, monkeypatch, already_exited):
    """A PID may disappear after the final liveness read but before cleanup signals it."""
    pid = 123456789
    (tmp_path / "helper" / "pid").write_text(str(pid))
    live_reads = iter([True, True])
    clock = iter([0, 11])
    monkeypatch.setattr(sys.modules[__name__], "running", lambda observed: next(live_reads, False))
    monkeypatch.setattr(time, "monotonic", lambda: next(clock, 11))
    signals = []

    def signal_owned(observed, sig):
        assert observed == pid and sig == signal.SIGKILL
        signals.append(observed)
        if already_exited:
            raise ProcessLookupError
    monkeypatch.setattr(os, "kill", signal_owned)
    if already_exited:
        helper.release()
    else:
        with pytest.raises(pytest.fail.Exception, match="did not exit after release"):
            helper.release()
    assert signals == [pid]


@pytest.fixture
def expire(monkeypatch):
    """Time out the next Git command containing one exact argument, before or after it runs.

    ``when`` filters by working directory; ``stop`` runs first and can raise another interruption.
    ``code`` reports that exit instead of a timeout; a negative one means a signal killed Git.
    """
    def arm(argument, after=False, when=lambda cwd: True, stop=lambda: None, code=None):
        run, armed = subprocess.run, [True]

        def once(command, *args, **kwargs):
            if armed and argument in command and when(Path(kwargs.get("cwd") or ".")):
                armed.clear()
                if after:
                    run(command, *args, **kwargs)
                stop()
                if code is not None:
                    return subprocess.CompletedProcess(command, code, "", "PRIVATE")
                raise subprocess.TimeoutExpired(command, kwargs["timeout"], output="PRIVATE")
            return run(command, *args, **kwargs)
        monkeypatch.setattr(subprocess, "run", once)
    return arm


def prepare(delivery, mode):
    if mode == "enrolled":
        delivery[0].projects["demo"].initial_max_repairs = 5
    elif mode == "published":
        publish(delivery)
        delivery[2].findings = [finding(delivery)]


def interrupt_commit(delivery, expire, after=False):
    delivery[3].hooks["implementer"] = lambda workspace: expire("commit", after)
    failed = submit(delivery)
    assert failed["error_code"] == "GitTimeout", failed
    return failed


@pytest.mark.parametrize("mode", ["zero-budget", "published"])
def test_live_git_helper_admits_no_successor(delivery, helper, mode):
    """Uses no new API, so it also demonstrates the overlap on the original source."""
    prepare(delivery, mode)
    helper.arm("status")
    failed = submit(delivery)
    assert failed["status"] == "blocked" and helper.alive(), failed
    calls, pushes = list(delivery[3].calls), delivery[2].pushes
    delivery = restart(delivery)
    ticked = delivery[-1].tick("demo", delivery[2])
    result = submit(delivery)
    assert helper.alive() and not (Path(failed["workspace"]) / "late.txt").exists()
    assert delivery[3].calls == calls and delivery[2].pushes == pushes
    assert ticked is None and result["error_code"] == DRAIN
    assert not any("resume_attempts" in entry for entry in result.get("repairs", []))
    delivery[1].close()


@pytest.mark.parametrize("mode,operation", [("zero-budget", "status"), ("published", "status"), ("enrolled", "add")])
def test_drained_helper_resumes_finished_author_work_once(delivery, helper, tmp_path, mode, operation):
    prepare(delivery, mode)
    helper.arm(operation)
    failed = submit(delivery)
    marker = failed["git_timeout"]
    item = {"git": True, "run_id": marker["run_id"], "operation": operation}
    assert failed["error_code"] == "GitTimeout" and failed["interrupted_items"] == [item]
    assert submit(delivery)["error_code"] == DRAIN
    helper.release()
    workspace = Path(failed["workspace"])
    (workspace / "late.txt").rename(tmp_path / "preserved-late.txt")
    (workspace / ".git" / "index.lock").unlink(missing_ok=True)

    calls = list(delivery[3].calls)
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = factory.reconcile_interrupted(JOB)
    assert manifest["items"] == [item]
    with pytest.raises(ConfigError, match="explicit evidence"):
        factory.reconcile_interrupted(JOB, manifest)
    reconciled = factory.reconcile_interrupted(JOB, attest(manifest))
    assert reconciled["recovery"]["git_timeout"] == marker and "git_timeout" not in reconciled
    result = submit(delivery)
    assert result["status"] == ("published" if mode == "published" else "dry-run"), result
    assert delivery[3].calls == calls + ["diff_reviewer"]
    assert git(workspace, "show", "HEAD:README") == "Edit"
    assert result["recoveries"][-1]["git_timeout"] == marker and "recovery" not in result
    assert len(result.get("repairs", [])) == (mode == "published")
    assert result.get("initial_repair", {}).get("receipts", []) == []


@pytest.mark.parametrize("after", [False, True], ids=["before-commit", "after-commit"])
def test_enrolled_commit_timeout_resumes_its_exact_intent(delivery, expire, after):
    prepare(delivery, "enrolled")
    failed = interrupt_commit(delivery, expire, after)
    intent = copy.deepcopy(failed["initial_repair"]["commit_intent"])
    calls = list(delivery[3].calls)
    assert failed["initial_repair"]["drain_required"] and "PRIVATE" not in json.dumps(failed)
    assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls
    reconcile_delivery(delivery)
    result = submit(delivery)
    assert result["status"] == "dry-run", result
    workspace = Path(result["workspace"])
    assert git(workspace, "rev-parse", "HEAD^") == intent["parent"]
    assert git(workspace, "rev-parse", "HEAD^{tree}") == intent["tree"]
    assert result["initial_repair"]["commit_intent"] == intent
    assert result["initial_repair"]["receipts"] == [] and result["initial_repair"]["limit"] == 5
    assert delivery[3].calls == calls + ["diff_reviewer"]


@pytest.mark.parametrize("mode", ["zero-budget", "enrolled"])
def test_reset_baseline_timeout_waits_before_the_author_starts(delivery, expire, mode):
    prepare(delivery, mode)
    replaceable(delivery, "implementer", partial_work="reset")
    delivery[3].hooks["plan_reviewer"] = lambda workspace: expire("--ignored=matching")
    failed = submit(delivery)
    assert failed["error_code"] == "GitTimeout" and failed["interrupted_items"][0]["git"]
    row = stage(delivery[1], JOB, "implementer")
    assert row.status == "blocked" and row.attempts == 0
    assert submit(delivery)["error_code"] == DRAIN and "implementer" not in delivery[3].calls
    reconcile_delivery(delivery)
    assert submit(delivery)["status"] == "dry-run"
    assert delivery[3].calls.count("implementer") == 1


def test_timeout_while_verifying_recovery_needs_a_second_drain(delivery, expire):
    from oh_factory.scm import GitTimeout
    first = interrupt_commit(delivery, expire)["git_timeout"]
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted(JOB))
    factory.reconcile_interrupted(JOB, manifest)
    calls = list(delivery[3].calls)
    expire("symbolic-ref")
    with pytest.raises(GitTimeout) as raised:
        submit(delivery)
    assert "PRIVATE" not in "".join(traceback.format_exception(raised.value))
    second = delivery[1].delivery(JOB)["git_timeout"]
    assert second["run_id"] != first["run_id"]
    assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls
    with pytest.raises(ConfigError, match="manifest changed"):
        factory.reconcile_interrupted(JOB, manifest)
    reconcile_delivery(delivery)
    result = submit(delivery)
    assert result["status"] == "dry-run"
    assert [entry["git_timeout"] for entry in result["recoveries"]] == [first, second]


def test_new_timeout_voids_an_unapplied_attestation(delivery, expire, monkeypatch):
    from oh_factory.scm import GitTimeout
    first = interrupt_commit(delivery, expire)["git_timeout"]
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted(JOB))
    before = delivery[1].delivery(JOB)

    def leased_poll(self, issue, data):
        # Stands in for legacy Autofix polling, which reads the checkout under the lease.
        if self.store.db.execute("SELECT 1 FROM leases").fetchone():
            self._head(Path(data["workspace"]))
        return False
    monkeypatch.setattr(Delivery, "_legacy_poll", leased_poll)
    expire("rev-parse")
    with pytest.raises(GitTimeout):
        submit(delivery)
    saved = delivery[1].delivery(JOB)
    assert saved["git_timeout"]["superseded"] == [first]
    ignored = ("git_timeout", "updated_at")
    assert ({k: v for k, v in saved.items() if k not in ignored}
            == {k: v for k, v in before.items() if k not in ignored})
    item, = delivery[1].interrupted_items(JOB)
    assert item["run_id"] != first["run_id"]
    with pytest.raises(ConfigError, match="manifest changed"):
        factory.reconcile_interrupted(JOB, manifest)
    reconcile_delivery(delivery)
    assert submit(delivery)["status"] == "dry-run"


def test_review_recovery_timeout_blocks_the_replacement_reviewer(initial, expire):
    from oh_factory.scm import GitTimeout
    factory, _, plan = blocked(initial)
    env = initial[0]
    calls = list(env[3].calls)
    expire("symbolic-ref")
    with pytest.raises(GitTimeout):
        factory.reconcile_review(3, "plan_reviewer", plan)
    with pytest.raises(StageBlocked) as refused:
        factory.reconcile_review(3, "plan_reviewer")
    assert refused.value.code == DRAIN
    assert submit(env)["error_code"] == DRAIN and env[3].calls == calls


@pytest.mark.parametrize("change", ["run_id", "no_findings", "lease"])
def test_refused_git_reconciliation_changes_nothing(delivery, expire, change):
    interrupt_commit(delivery, expire)
    store = delivery[1]
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted(JOB))
    if change == "lease":
        assert store.claim(JOB, "live-coordinator", 3600)
    else:
        manifest["items"][0][change] = "stale" if change == "run_id" else True
    before = snapshot(store)
    with pytest.raises((ConfigError, StageBlocked)):
        factory.reconcile_interrupted(JOB, manifest)
    assert snapshot(store) == before


def test_write_after_git_attestation_blocks_until_restored(delivery, expire):
    interrupt_commit(delivery, expire)
    late = Path(reconcile_delivery(delivery)["workspace"]) / "late.txt"
    calls = list(delivery[3].calls)
    late.write_text("the attestation was wrong")
    assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls
    late.unlink()
    assert submit(delivery)["status"] == "dry-run"


def test_timeout_during_running_checks_keeps_one_item(delivery, expire, monkeypatch):
    prepare(delivery, "enrolled")
    environment = delivery[-1].check_environment

    def arm(project):
        expire("rev-parse")  # The next Git call reads HEAD after the checks finish.
        return environment(project)
    monkeypatch.setattr(delivery[-1], "check_environment", arm)
    failed = submit(delivery)
    assert failed["error_code"] == "GitTimeout" and "git_timeout" not in failed
    item, = failed["interrupted_items"]
    assert item["checks"] and item["run_id"] == failed["checks"]["run_id"]


@pytest.mark.parametrize("operation", ["bundle", "push"])
def test_only_workspace_git_during_push_needs_a_drain(delivery, expire, tmp_path, operation):
    enable(delivery)
    scm, bare = delivery[2], tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(bare))
    publisher = GitRemote()
    publisher.remote, publisher.agent_env, publisher._git_env = str(bare), None, lambda: None
    scm.push = publisher.push
    expire(operation)
    failed = submit(delivery)
    assert failed["error_code"] == ("GitTimeout" if operation == "bundle" else "GitFailed"), failed
    assert ("git_timeout" in failed) == (operation == "bundle")
    del scm.push
    if operation == "bundle":
        assert submit(delivery)["error_code"] == DRAIN and scm.pushes == 0
        reconcile_delivery(delivery)
    assert submit(delivery)["status"] == "published" and scm.pushes == 1


def test_fresh_checkout_timeout_retries_in_a_new_directory(delivery, expire):
    expire("switch")
    failed = submit(delivery)
    assert failed["error_code"] == "GitTimeout" and "git_timeout" not in failed
    abandoned, = Path(failed["workspace"]).parent.glob("*-checkout-*")
    result = submit(delivery)
    assert result["status"] == "dry-run" and abandoned.is_dir()


def prepared(store, job=JOB):
    """Match the prepared directory, but only once its receipt is saved."""
    def when(cwd):
        install = (store.delivery(job) or {}).get("checkout_install")
        return bool(install) and cwd.name == install["name"]
    return when


def record_clones(scm, monkeypatch):
    checkout, cloned = scm.checkout, []

    def clone(workspace, *args):
        cloned.append(workspace)
        return checkout(workspace, *args)
    monkeypatch.setattr(scm, "checkout", clone)
    return cloned


def stop_before_install(delivery, monkeypatch):
    """Interrupt the first delivery with a verified prepared checkout that is not installed yet."""
    rename = Path.rename

    def stop(source, target):
        if "-checkout-" in source.name:
            raise KeyboardInterrupt
        return rename(source, target)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", stop)
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
    data = delivery[1].delivery(JOB)
    return Path(data["workspace"]).with_name(data["checkout_install"]["name"])


def test_live_helper_in_a_prepared_checkout_never_reaches_the_installed_one(delivery, helper, monkeypatch):
    """Uses no new API, so it also demonstrates the reuse on the original source."""
    abandoned = stop_before_install(delivery, monkeypatch)
    delivery = restart(delivery)
    helper.configure(abandoned, "Base\n")
    helper.shorten("status")
    failed = submit(delivery)
    assert failed["error_code"] == "GitTimeout" and "git_timeout" not in failed, failed
    assert helper.alive()
    result = submit(delivery)
    assert result["status"] == "dry-run" and helper.alive(), result
    helper.release()
    assert (abandoned / "late.txt").is_file()
    assert not (Path(result["workspace"]) / "late.txt").exists()
    delivery[1].close()


def test_signal_killed_git_in_a_prepared_checkout_never_reaches_the_installed_one(
        delivery, helper, tmp_path, monkeypatch):
    """Uses no new API, so it also demonstrates the reuse on the original source."""
    from test_baseline_drain import kill_git  # That module imports this one.
    abandoned = stop_before_install(delivery, monkeypatch)
    delivery = restart(delivery)
    helper.configure(abandoned, "Base\n")
    watcher = threading.Thread(target=kill_git, args=(helper, tmp_path), daemon=True)
    watcher.start()
    with pytest.raises(StageBlocked) as killed:
        submit(delivery)
    watcher.join(30)
    assert not watcher.is_alive()
    assert killed.value.code == "GitFailed" and helper.alive() and not helper.git_alive()
    # Git is dead. Its stale lock would otherwise stop the original source before it shows the harm.
    (abandoned / ".git" / "index.lock").unlink(missing_ok=True)
    marked = delivery[1].delivery(JOB)["checkout_install"].get("unverified")
    result = submit(delivery)
    assert result["status"] == "dry-run" and helper.alive(), result
    helper.release()
    assert not (Path(result["workspace"]) / "late.txt").exists()
    assert (abandoned / "late.txt").is_file()
    assert marked
    delivery[1].close()


@pytest.mark.parametrize("mode", ["zero-budget", "enrolled"])
def test_prepared_signal_waits_for_submit_then_clones_again(delivery, expire, monkeypatch, mode):
    prepare(delivery, mode)
    store, cloned = delivery[1], record_clones(delivery[2], monkeypatch)

    def killed():
        failure = StageBlocked("git status failed (exit -9)", "GitFailed")
        failure.signaled = True
        raise failure
    expire("status", when=prepared(store), stop=killed)
    failed = submit(delivery)
    assert failed["error_code"] == "GitFailed" and failed["checkout_install"].get("unverified"), failed
    assert store.delivery(JOB)["checkout_install"] == failed["checkout_install"]
    assert "git_timeout" not in failed and "interrupted_items" not in failed
    assert not failed.get("initial_repair", {}).get("drain_required")

    delivery = restart(delivery)
    assert delivery[-1].tick("demo", delivery[2]) is None and len(cloned) == 1
    result = submit(delivery)
    assert result["status"] == "dry-run" and "checkout_install" not in result, result
    assert len(cloned) == 2 and cloned[0].is_dir() and not cloned[1].exists()
    assert delivery[3].calls == ["planner", "plan_reviewer", "implementer", "diff_reviewer"]
    assert result.get("initial_repair", {}).get("receipts", []) == []
    delivery[1].close()


@pytest.mark.parametrize("mode", ["zero-budget", "enrolled"])
def test_prepared_timeout_clones_again_without_a_drain(delivery, expire, monkeypatch, mode):
    prepare(delivery, mode)
    store, cloned = delivery[1], record_clones(delivery[2], monkeypatch)
    expire("status", when=prepared(store))
    failed = submit(delivery)
    assert failed["error_code"] == "GitTimeout" and failed["checkout_install"]["unverified"], failed
    assert "git_timeout" not in failed and "interrupted_items" not in failed
    assert not failed.get("initial_repair", {}).get("drain_required")
    before = snapshot(store)
    with pytest.raises((ConfigError, StageBlocked)):
        Delivery(delivery[-1], "demo", delivery[2]).reconcile_interrupted(JOB)
    assert snapshot(store) == before

    delivery = restart(delivery)
    result = delivery[-1].tick("demo", delivery[2])
    assert result["status"] == "dry-run" and "checkout_install" not in result, result
    assert len(cloned) == 2 and cloned[0].is_dir() and not cloned[1].exists()
    assert delivery[3].calls == ["planner", "plan_reviewer", "implementer", "diff_reviewer"]
    assert result.get("initial_repair", {}).get("receipts", []) == []
    delivery[1].close()


@pytest.mark.parametrize("code", ["GitFailed", "SourceMismatch", "CheckoutRecoveryRequired"])
def test_refused_replacement_clone_is_recorded_until_submit(delivery, expire, monkeypatch, code):
    cloned = record_clones(delivery[2], monkeypatch)
    expire("status", when=prepared(delivery[1]))
    timed_out = submit(delivery)
    assert timed_out["error_code"] == "GitTimeout"
    workspace, marked = Path(timed_out["workspace"]), timed_out["checkout_install"]
    delivery = restart(delivery)
    _, store, scm, agents, coordinator = delivery
    clone, occupied = scm.checkout, code == "CheckoutRecoveryRequired"

    def refuse(*args):
        result = clone(*args)
        if not occupied:
            raise StageBlocked("fixture clone refused", code)
        workspace.mkdir()  # The new clone verifies, then finds its destination occupied.
        return result

    with monkeypatch.context() as patch:
        patch.setattr(scm, "checkout", refuse)
        assert coordinator.tick("demo", scm)["error_code"] == code
        saved = store.delivery(JOB)
        assert saved["status"] == "blocked" and saved["error_code"] == code
        assert saved["interrupted_error"] is None and not saved.get("base_sha")
        run = store.db.execute("SELECT status,error_code FROM runs WHERE job_id=?", (JOB,)).fetchone()
        assert tuple(run) == ("blocked", code)
        if occupied:  # The marker is gone, but this attempt still started from a marked receipt.
            assert saved["checkout_install"]["name"] == cloned[1].name
            assert "unverified" not in saved["checkout_install"]
        else:
            assert saved["checkout_install"] == marked and marked["unverified"]
        assert coordinator.tick("demo", scm) is None
        assert len(cloned) == 2 and agents.calls == []

    if occupied:
        workspace.rmdir()
    result = submit(delivery)
    assert result["status"] == "dry-run" and "checkout_install" not in result, result
    assert len(cloned) == (2 if occupied else 3) and cloned[0].is_dir()
    assert agents.calls == ["planner", "plan_reviewer", "implementer", "diff_reviewer"]
    store.close()


@pytest.mark.parametrize("cut", ["interrupt", "lease", "clear-save"])
def test_next_owner_never_reuses_an_unverified_checkout(delivery, expire, monkeypatch, cut):
    store, cloned, saved = delivery[1], record_clones(delivery[2], monkeypatch), []

    def interrupt():
        raise KeyboardInterrupt

    def lose_lease():
        with store.db:
            store.db.execute("UPDATE leases SET expires=0")
        saved.append(snapshot(store))

    if cut == "clear-save":
        save, seen = store.save_delivery, []

        def fail_clear(job, data, **kwargs):
            if "unverified" in data.get("checkout_install", {}):
                seen.append("marked")
            elif seen == ["marked"]:
                seen.append("failed")
                raise OSError("fixture disk is full")
            return save(job, data, **kwargs)
        monkeypatch.setattr(store, "save_delivery", fail_clear)
        assert submit(delivery)["error_code"] == "OSError" and "failed" in seen
    elif cut == "interrupt":
        expire("status", when=prepared(store), stop=interrupt)
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
    else:
        expire("status", when=prepared(store), stop=lose_lease)
        with pytest.raises(StageBlocked) as lost:
            submit(delivery)
        assert lost.value.code == "LeaseLost" and [snapshot(store)] == saved
    assert store.delivery(JOB)["checkout_install"]["unverified"]

    delivery = restart(delivery)
    result = delivery[-1].tick("demo", delivery[2])
    assert result["status"] == "dry-run", result
    assert len(cloned) == 2 and cloned[0].is_dir()
    delivery[1].close()


@pytest.mark.parametrize("change,code", [
    (None, None), ("dirty", "DirtyWorkspace"), ("head", "HeadMismatch"), ("config", "GitFailed")])
def test_returned_git_keeps_the_prepared_checkout(delivery, monkeypatch, change, code):
    cloned = record_clones(delivery[2], monkeypatch)
    staged = stop_before_install(delivery, monkeypatch)
    install = delivery[1].delivery(JOB)["checkout_install"]
    assert "unverified" not in install
    if change == "dirty":
        (staged / "local.txt").write_text("local work\n")
    elif change == "head":
        new_head(staged)
    elif change == "config":
        (staged / ".git" / "config").write_text("[broken\n")  # Git exits with an ordinary error.
    if change:
        with pytest.raises(StageBlocked) as refused:
            submit(delivery)
        assert refused.value.code == code and staged.is_dir()
        assert delivery[1].delivery(JOB)["checkout_install"] == install
    else:
        assert submit(delivery)["status"] == "dry-run" and not staged.exists()
    assert cloned == [staged]


def replacing(autofix, monkeypatch):
    """A reviewed delivery whose next tick replaces its checkout with a newer base."""
    _, stopped = reviewed_auth_failure(autofix, monkeypatch)
    old = Path(stopped["workspace"])
    with (old / ".git" / "info" / "exclude").open("a") as excludes:
        excludes.write("\nnotes.txt\n")
    (old / "notes.txt").write_text("private note")
    advance_fixture_base(autofix[-1])
    assert autofix[0].discover()["attempts"] == 1
    return stopped, old, record_clones(autofix[2], monkeypatch)


def interrupt_rename(factory, monkeypatch, matches):
    rename = Path.rename

    def stop(source, target):
        moved = rename(source, target)
        if matches(source, target):
            raise KeyboardInterrupt
        return moved
    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", stop)
        with pytest.raises(KeyboardInterrupt):
            factory.c.tick("demo")


def time_out_replacement(autofix, expire, monkeypatch, old, job, parked):
    factory = autofix[0]
    if parked:
        interrupt_rename(factory, monkeypatch, lambda source, target: source == old)
        factory = reopen(autofix)[0]
    expire("status", when=prepared(factory.store, job))
    failed = factory.c.tick("demo")
    assert failed["error_code"] == "GitTimeout" and failed["checkout_install"]["unverified"], failed
    assert "git_timeout" not in failed and old.exists() == (not parked)
    return factory


@pytest.mark.parametrize("case", ["present", "parked", "restore-fails", "restore-interrupted"])
def test_replacement_timeout_keeps_the_old_checkout(autofix, expire, monkeypatch, case):
    stopped, old, cloned = replacing(autofix, monkeypatch)
    job, scm, agents = stopped["job_id"], autofix[2], autofix[3]
    authored = agents.calls.count("implementer")
    factory = time_out_replacement(autofix, expire, monkeypatch, old, job, parked=case != "present")

    def restoring(source, target):
        return target == old and source.name.endswith("-previous")

    if case == "restore-fails":
        rename = Path.rename

        def fail(source, target):
            if restoring(source, target):
                raise OSError("temporary directory rename failure")
            return rename(source, target)
        with monkeypatch.context() as patch:
            patch.setattr(Path, "rename", fail)
            assert factory.c.tick("demo")["error_code"] == "OSError"
    elif case == "restore-interrupted":
        interrupt_rename(factory, monkeypatch, restoring)
    assert factory.store.delivery(job)["checkout_install"]["unverified"] and len(cloned) == 1
    assert old.exists() == (case in ("present", "restore-interrupted"))

    factory = reopen((factory, *autofix[1:]))[0]
    result = factory.c.tick("demo")
    assert result["status"] == "published", result
    assert result["base_sha"] == git(autofix[-1], "rev-parse", "HEAD")
    backup, = map(Path, result["previous_checkouts"])
    assert len(cloned) == 2 and cloned[0].is_dir() and backup.name == f"{cloned[1].name}-previous"
    assert (backup / "notes.txt").read_text() == "private note"
    assert git(backup, "rev-parse", "HEAD") == stopped["reviewed_sha"]
    assert scm.pushes == scm.creates == 1 and agents.calls.count("implementer") == authored + 1


@pytest.mark.parametrize("change,code", [("head", "HeadMismatch"), ("collision", "CheckoutRecoveryRequired")])
def test_unsafe_restoration_keeps_every_checkout(autofix, expire, monkeypatch, change, code):
    stopped, old, cloned = replacing(autofix, monkeypatch)
    job = stopped["job_id"]
    factory = time_out_replacement(autofix, expire, monkeypatch, old, job, parked=True)
    backup = cloned[0].with_name(f"{cloned[0].name}-previous")
    if change == "head":
        git(backup, "commit", "--allow-empty", "-m", "test: unrelated local head")
    else:
        old.mkdir()
        (old / "operator.txt").write_text("operator work")
    head = git(backup, "rev-parse", "HEAD")
    refused = factory.c.submit("demo", int(job.rsplit("-", 1)[1]))
    saved = factory.store.delivery(job)
    assert refused["error_code"] == saved["error_code"] == code and saved["status"] == "blocked"
    assert saved["interrupted_error"] is None and saved["checkout_install"]["unverified"]
    assert len(cloned) == 1 and cloned[0].is_dir()
    kept = old if change == "head" else backup
    assert (kept / "notes.txt").read_text() == "private note" and git(kept, "rev-parse", "HEAD") == head
    assert (old / "operator.txt").exists() == (change == "collision")

    if change == "head":
        git(old, "reset", "--hard", stopped["reviewed_sha"])
    else:
        old.rename(old.with_name("operator-work"))
    # Unlike an ordinary delivery, an Autofix source refresh stays eligible for tick.
    result = factory.c.tick("demo")
    assert result["status"] == "published" and len(cloned) == 2, result
    kept, = map(Path, result["previous_checkouts"])
    assert (kept / "notes.txt").read_text() == "private note"


@pytest.mark.parametrize("case", ["old", "new", "restored"])
def test_canonical_timeout_during_replacement_still_needs_a_drain(autofix, expire, monkeypatch, case):
    stopped, old, cloned = replacing(autofix, monkeypatch)
    job, scm, factory = stopped["job_id"], autofix[2], autofix[0]
    if case == "restored":
        factory = time_out_replacement(autofix, expire, monkeypatch, old, job, parked=True)
    store = factory.store

    def canonical(cwd):
        return (cwd == old and bool(store.delivery(job).get("checkout_install"))
                and (case != "new" or any(old.parent.glob("*-previous"))))
    expire("status", when=canonical)
    failed = factory.c.tick("demo")
    assert failed["error_code"] == "GitTimeout" and failed["git_timeout"]["operation"] == "status", failed
    assert ("unverified" in failed["checkout_install"]) == (case == "restored")
    number = int(job.rsplit("-", 1)[1])
    assert factory.c.submit("demo", number)["error_code"] == DRAIN and len(cloned) == 1

    owner = Delivery(factory.c, "demo", scm)
    manifest = attest(owner.reconcile_interrupted(job))
    stale = copy.deepcopy(manifest)
    stale["items"][0]["run_id"] = "stale"
    before = snapshot(store)
    with pytest.raises(ConfigError, match="manifest changed"):
        owner.reconcile_interrupted(job, stale)
    assert snapshot(store) == before
    owner.reconcile_interrupted(job, manifest)
    result = factory.c.submit("demo", number)
    assert result["status"] == "published" and len(cloned) == (2 if case == "restored" else 1), result
    backup, = map(Path, result["previous_checkouts"])
    assert (backup / "notes.txt").read_text() == "private note"
    assert result["recoveries"][-1]["git_timeout"] == failed["git_timeout"]


def test_fresh_evidence_restart_keeps_recovery_history(autofix, monkeypatch):
    factory, base = autofix[0], autofix[-1]
    _, stopped = reviewed_auth_failure(autofix, monkeypatch)
    saved = factory.store.delivery(stopped["job_id"])
    saved["recoveries"] = [{"git_timeout": {"run_id": "earlier", "operation": "status"}}]
    factory.store.save_delivery(stopped["job_id"], saved)
    advance_fixture_base(base)
    assert factory.discover()["attempts"] == 1
    result = factory.c.tick("demo")
    assert result["status"] == "published" and result["previous_checkouts"], result
    assert result["recoveries"] == saved["recoveries"]
