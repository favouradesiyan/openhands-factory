"""A local Git timeout needs an attested drain: killing Git does not stop its filters (#26)."""
import copy
import json
import os
import shlex
import signal
import subprocess
import sys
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
from test_autofix_recovery import advance_fixture_base, reviewed_auth_failure
from test_delivery import delivery, enable, submit
from test_feedback import finding, publish, restart
from test_initial_repair import initial
from test_lease_ownership import snapshot
from test_lease_recovery import attest
from test_review_recovery import blocked
from test_writer_handoff import replaceable, stage

JOB = "demo:issue-3"
DRAIN = "WorkspaceDrainRequired"

# The first run waits, then writes late; later runs act as `cat`. The deadline bounds an aborted test.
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
        pid.write(str(os.getpid()))
    deadline = time.monotonic() + 60
    while not (state / "release").exists() and time.monotonic() < deadline:
        time.sleep(.01)
    Path("late.txt").write_text("late write")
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
    """The implementer configures a real clean filter that outlives its timed-out Git parent."""
    state, script = tmp_path / "helper", tmp_path / "filter.py"
    state.mkdir()
    script.write_text(FILTER)
    pid_file, run = state / "pid", subprocess.run

    def configure(workspace):
        (workspace / "README").write_text("Edit\n")  # Same size as Base, so status must run the filter.
        # Closing stderr releases the pipe subprocess.run reads; stdout is Git's private pipe.
        command = shlex.join([sys.executable, "-I", "-S", str(script), str(state)])
        git(workspace, "config", "filter.slow.clean", f"exec {command} 2>/dev/null")
        attributes = workspace / ".git" / "info" / "attributes"
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text("README filter=slow\n")

    def arm(operation):
        delivery[3].hooks["implementer"] = configure

        def shorten(command, *args, **kwargs):
            if operation in command and not pid_file.exists():
                kwargs["timeout"] = 3
            return run(command, *args, **kwargs)
        monkeypatch.setattr(subprocess, "run", shorten)

    def alive():
        return pid_file.exists() and running(int(pid_file.read_text()))

    def release():
        (state / "release").touch()
        deadline = time.monotonic() + 10
        while alive() and time.monotonic() < deadline:
            time.sleep(.01)
        if alive():
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
            pytest.fail("fixture Git filter did not exit after release")

    try:
        yield SimpleNamespace(arm=arm, alive=alive, release=release)
    finally:
        release()


@pytest.fixture
def expire(monkeypatch):
    """Time out the next Git command containing one exact argument, before or after it runs."""
    def arm(argument, after=False):
        run, armed = subprocess.run, [True]

        def once(command, *args, **kwargs):
            if armed and argument in command:
                armed.clear()
                if after:
                    run(command, *args, **kwargs)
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
