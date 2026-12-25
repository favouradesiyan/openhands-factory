"""A coordinator that dies during post-author Git leaves a drain marker, because Git can outlive it (#26)."""
import os
import signal
import subprocess
import threading
import time
import traceback
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from oh_factory import delivery as delivery_module
from oh_factory.coordinator import Coordinator
from oh_factory.delivery import Delivery
from oh_factory.errors import ConfigError, StageBlocked, StateReconciliationError
from oh_factory.lease import Lease
from oh_factory.scm import GitTimeout, git
from oh_factory.state import StateStore
from test_autofix import autofix, discover_one, ready  # noqa: F401
from test_delivery import delivery, new_head, submit  # noqa: F401
from test_feedback import restart
from test_git_drain import DRAIN, JOB, expire, helper, interrupt_commit, prepare  # noqa: F401
from test_initial_repair import initial  # noqa: F401
from test_lease_ownership import snapshot
from test_lease_recovery import attest

MODES = pytest.mark.parametrize("mode", ["zero-budget", "enrolled"])


def interrupt():
    raise KeyboardInterrupt


def pending(data, operation=None):
    marker = data.get("git_timeout") or {}
    return bool(marker.get("pending")) and operation in (None, marker["operation"])


def author_commits(result, parent=None):
    return int(git(Path(result["workspace"]), "rev-list", "--count", f"{parent or result['base_sha']}..HEAD"))


def lock_index(workspace):
    (workspace / ".git" / "index.lock").touch()


def has_dispatch(store):
    return "dispatch" in store.delivery(JOB).get("initial_repair", {})


def finish(delivery, failed, calls, commits=1):
    """Resume finished author work without replaying the author or changing the repair ledger."""
    result = submit(delivery)
    assert result["status"] == "dry-run", result
    assert delivery[3].calls == calls + ["diff_reviewer"] and author_commits(result) == commits
    before, after = failed.get("initial_repair", {}), result.get("initial_repair", {})
    assert [after.get(k) for k in ("receipts", "limit")] == [before.get(k) for k in ("receipts", "limit")]
    return result


def kill_fork(store, helper, run):
    """SIGKILL a fork running ``run``, and only it, while its Git waits for the filter.

    ``run`` must open its own store. The child's fakes are copies, so callers count agent calls
    and pushes only in the parent.
    """
    store.close()  # SQLite connections must not cross a fork.
    child = os.fork()
    if child == 0:
        try:
            result = run()
            os.write(2, f"fixture coordinator returned early: {result}\n".encode())
        except BaseException:
            os.write(2, traceback.format_exc().encode())
        finally:
            os._exit(1)  # Never run pytest or fixture cleanup in the child.
    deadline = time.monotonic() + 30
    while not helper.alive() and time.monotonic() < deadline:
        exited, status = os.waitpid(child, os.WNOHANG)
        if exited:
            pytest.fail(f"fixture coordinator exited before Git ran the filter: {status}")
        time.sleep(.01)
    os.kill(child, signal.SIGKILL)
    _, status = os.waitpid(child, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    assert helper.alive() and helper.git_alive()


def kill_coordinator(delivery, helper):
    cfg, store, scm, agents, _ = delivery
    kill_fork(store, helper, lambda: Coordinator(cfg, StateStore(cfg.state_db), agents.factory,
                                                 skip_preflight=True).submit("demo", 3, scm))
    return restart(delivery)


@pytest.mark.parametrize("mode", ["zero-budget", "published", "enrolled"])
def test_killed_coordinator_leaves_a_drain_for_post_author_git(delivery, helper, tmp_path, mode):
    """Git runs the filter from ``status``, or from ``add`` when enrolled."""
    prepare(delivery, mode)
    delivery[3].hooks["implementer"] = helper.configure
    old_head = (delivery[1].delivery(JOB) or {}).get("reviewed_sha")
    calls, pushes = list(delivery[3].calls), delivery[2].pushes
    delivery = kill_coordinator(delivery, helper)
    _, store, scm, agents, coordinator = delivery

    saved = store.delivery(JOB)
    marker = saved["git_timeout"]
    assert marker["pending"] and marker["operation"] == "post-author"
    assert "commit_intent" not in saved.get("initial_repair", {})
    assert submit(delivery) is None  # The dead coordinator's lease has not expired.
    with store.db:
        store.db.execute("UPDATE leases SET expires=0")
    assert coordinator.tick("demo", scm)["error_code"] == DRAIN
    result = submit(delivery)
    assert result["error_code"] == DRAIN and helper.alive() and helper.git_alive()
    assert agents.calls == calls and scm.pushes == pushes
    assert not any("resume_attempts" in entry for entry in result.get("repairs", []))
    workspace = Path(saved["workspace"])
    assert git(workspace, "rev-parse", "HEAD") == (old_head or saved["base_sha"])

    helper.release()
    assert not helper.alive() and not helper.git_alive()
    (workspace / "late.txt").rename(tmp_path / "preserved-late.txt")
    (workspace / ".git" / "index.lock").unlink(missing_ok=True)
    factory = Delivery(coordinator, "demo", scm)
    manifest = factory.reconcile_interrupted(JOB)
    assert manifest["items"] == [{"git": True, "run_id": marker["run_id"], "operation": "post-author"}]
    with pytest.raises(ConfigError, match="explicit evidence"):
        factory.reconcile_interrupted(JOB, manifest)
    factory.reconcile_interrupted(JOB, attest(manifest))

    result = submit(delivery)
    assert result["status"] == ("published" if mode == "published" else "dry-run"), result
    assert agents.calls == calls + ["diff_reviewer"]
    assert scm.pushes == pushes + (mode == "published")
    assert author_commits(result, old_head) == 1 and git(workspace, "show", "HEAD:README") == "Edit"
    assert "git_timeout" not in result and result["recoveries"][-1]["git_timeout"] == marker
    assert len(result.get("repairs", [])) == (mode == "published")
    assert result.get("initial_repair", {}).get("receipts", []) == []
    store.close()


@MODES
def test_git_killed_by_a_signal_keeps_the_marker(delivery, helper, tmp_path, mode):
    """Only Git dies: its filter keeps running, so ``GitFailed`` must not admit a successor."""
    prepare(delivery, mode)
    _, store, _, agents, _ = delivery
    agents.hooks["implementer"] = helper.configure

    def kill_git():
        deadline = time.monotonic() + 30
        while not helper.alive() and time.monotonic() < deadline:
            time.sleep(.01)
        if helper.alive():
            os.kill(int((tmp_path / "helper" / "git").read_text()), signal.SIGKILL)
    watcher = threading.Thread(target=kill_git, daemon=True)
    watcher.start()
    failed = submit(delivery)
    watcher.join(30)
    assert failed["error_code"] == "GitFailed" and helper.alive() and not helper.git_alive(), failed
    marker = store.delivery(JOB)["git_timeout"]
    assert marker["pending"] and has_dispatch(store) == (mode == "enrolled")
    assert failed["interrupted_items"] == [{"git": True, "run_id": marker["run_id"], "operation": "post-author"}]
    calls = list(agents.calls)
    assert submit(delivery)["error_code"] == DRAIN and helper.alive()
    assert agents.calls == calls and author_commits(failed) == 0

    helper.release()
    workspace = Path(failed["workspace"])
    (workspace / "late.txt").rename(tmp_path / "preserved-late.txt")
    (workspace / ".git" / "index.lock").unlink(missing_ok=True)
    reconcile_delivery(delivery)
    result = finish(delivery, failed, calls)
    assert result["recoveries"][-1]["git_timeout"] == marker
    assert git(workspace, "show", "HEAD:README") == "Edit"


@MODES
@pytest.mark.parametrize("committed", [False, True])
def test_failed_opening_save_runs_no_git(delivery, monkeypatch, mode, committed):
    prepare(delivery, mode)
    store, save, run = delivery[1], delivery[1].save_delivery, subprocess.run
    refused, commands = [], []

    def fail_open(job, data, **kwargs):
        if pending(data, "post-author") and not refused:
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
    failed = submit(delivery)
    assert failed["error_code"] == "OSError" and refused and commands == []
    assert "git_timeout" not in failed and "git_timeout" not in store.delivery(JOB)
    assert not has_dispatch(store)
    finish(delivery, failed, list(delivery[3].calls))


@MODES
@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("git_failed", [False, True])
def test_failed_clearing_save_follows_durable_marker(delivery, monkeypatch, git_failed, committed, mode):
    prepare(delivery, mode)
    store, save, seen = delivery[1], delivery[1].save_delivery, []

    def fail_clear(job, data, **kwargs):
        if pending(data, "post-author"):
            seen.append("marked")
        elif seen and "failed" not in seen:
            seen.append("failed")
            if committed:
                save(job, data, **kwargs)
            raise OSError("fixture disk is full")
        return save(job, data, **kwargs)
    monkeypatch.setattr(store, "save_delivery", fail_clear)
    if git_failed:
        delivery[3].hooks["implementer"] = lock_index
    if committed:
        with pytest.raises(StateReconciliationError):
            submit(delivery)
        saved = store.delivery(JOB)
        assert "failed" in seen and "git_timeout" not in saved and not has_dispatch(store)
        assert author_commits(saved) == (not git_failed)
        (Path(saved["workspace"]) / ".git" / "index.lock").unlink(missing_ok=True)
        finish(delivery, saved, list(delivery[3].calls))
        return
    failed = submit(delivery)
    assert failed["error_code"] == ("GitFailed" if git_failed else "OSError") and "failed" in seen
    marker = store.delivery(JOB)["git_timeout"]
    assert marker["pending"] and author_commits(failed) == (not git_failed)
    # A finished commit has already settled the dispatch through its intent.
    assert has_dispatch(store) == (mode == "enrolled" and git_failed)
    calls = list(delivery[3].calls)
    assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls
    (Path(failed["workspace"]) / ".git" / "index.lock").unlink(missing_ok=True)
    reconcile_delivery(delivery)
    result = finish(delivery, failed, calls)
    assert result["recoveries"][-1]["git_timeout"] == marker


@pytest.mark.parametrize("point", ["opened", "intent"])
@pytest.mark.parametrize("loss", ["successor", "heartbeat"])
def test_lost_lease_never_clears_the_marker(delivery, monkeypatch, loss, point):
    prepare(delivery, "enrolled")
    store, save, leases, saved = delivery[1], delivery[1].save_delivery, [], []
    if point == "opened":
        delivery[3].hooks["implementer"] = lock_index  # Git returns a refusal, but the owner is gone.

    class ObservedLease(Lease):
        def __enter__(self):
            leases.append(self)
            return super().__enter__()

    def lose(job, data, **kwargs):
        intent = bool(data["initial_repair"].get("commit_intent"))
        if pending(data, "post-author") and intent == (point == "intent") and not saved:
            if point == "opened":
                save(job, data, **kwargs)
            if loss == "successor":
                with store.db:
                    store.db.execute("UPDATE leases SET expires=0")
                assert store.claim(JOB, "successor", 3600)
            else:
                leases[-1].lost.set()  # The heartbeat failed, although the row still looks owned.
            saved.append(snapshot(store))
            if point == "opened":
                return None
        return save(job, data, **kwargs)
    monkeypatch.setattr(delivery_module, "Lease", ObservedLease)
    monkeypatch.setattr(store, "save_delivery", lose)
    with pytest.raises(StageBlocked) as lost:
        submit(delivery)
    assert lost.value.code == "LeaseLost" and saved
    assert pending(store.delivery(JOB))
    if point == "opened":
        assert has_dispatch(store)
    if loss == "successor":
        assert snapshot(store) == saved[0]
        store.release(JOB, "successor")
    calls = list(delivery[3].calls)
    assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls


@MODES
def test_interrupt_after_commit_resumes_the_same_commit(delivery, expire, mode):
    prepare(delivery, mode)
    delivery[3].hooks["implementer"] = lambda workspace: expire("commit", after=True, stop=interrupt)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    saved = delivery[1].delivery(JOB)
    head = git(Path(saved["workspace"]), "rev-parse", "HEAD")
    assert pending(saved) and author_commits(saved) == 1
    calls = list(delivery[3].calls)
    assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls
    reconcile_delivery(delivery)
    result = submit(delivery)
    assert result["status"] == "dry-run" and result["reviewed_sha"] == head, result
    assert delivery[3].calls == calls + ["diff_reviewer"]


@MODES
def test_returned_git_failure_needs_no_drain(delivery, mode):
    prepare(delivery, mode)
    delivery[3].hooks["implementer"] = lock_index
    failed = submit(delivery)  # A real `git add` refuses the locked index.
    assert failed["error_code"] == "GitFailed", failed
    assert "git_timeout" not in delivery[1].delivery(JOB) and "interrupted_items" not in failed
    assert not has_dispatch(delivery[1])
    calls = list(delivery[3].calls)
    assert submit(delivery)["error_code"] == "GitFailed" and delivery[3].calls == calls
    (Path(failed["workspace"]) / ".git" / "index.lock").unlink()
    finish(delivery, failed, calls)


def test_returned_failure_after_a_rejection_resumes_the_same_round(initial):
    delivery = initial[0]
    agents = delivery[3]

    def review(_):
        rejected = agents.calls.count("diff_reviewer") == 1
        agents.replies["diff_reviewer"] = "fix output\nVERDICT: REJECT" if rejected else "VERDICT: APPROVE"

    def implement(workspace):
        if agents.calls.count("implementer") == 2:
            (workspace / "revision.txt").write_text("revised\n")
            lock_index(workspace)
    agents.hooks.update(diff_reviewer=review, implementer=implement)
    failed = submit(delivery)
    assert failed["error_code"] == "GitFailed" and len(failed["initial_repair"]["receipts"]) == 1, failed
    assert not has_dispatch(delivery[1])
    (Path(failed["workspace"]) / ".git" / "index.lock").unlink()
    finish(delivery, failed, list(agents.calls), commits=2)


def test_returned_commit_failure_preserves_its_intent(delivery):
    prepare(delivery, "enrolled")
    locks = []

    def lock_branch(workspace):
        branch = git(workspace, "symbolic-ref", "--short", "HEAD")
        lock = workspace / ".git" / "refs" / "heads" / (branch + ".lock")
        lock.touch()
        locks.append(lock)

    delivery[3].hooks["implementer"] = lock_branch
    failed = submit(delivery)
    assert failed["error_code"] == "GitFailed" and "git commit failed" in failed["error"]
    intent = failed["initial_repair"]["commit_intent"]
    assert has_dispatch(delivery[1]) and "git_timeout" not in failed
    assert author_commits(failed) == 0
    locks[0].unlink()
    result = finish(delivery, failed, list(delivery[3].calls))
    workspace = Path(result["workspace"])
    assert git(workspace, "rev-parse", "HEAD^") == intent["parent"]
    assert git(workspace, "rev-parse", "HEAD^{tree}") == intent["tree"]


def test_finished_author_without_a_marker_stays_blocked(delivery, monkeypatch):
    """A crash before the opening save looks like an older record whose Git ran unmarked."""
    prepare(delivery, "enrolled")
    store, complete = delivery[1], delivery[1].complete

    def stop(job, stage, *args, **kwargs):
        complete(job, stage, *args, **kwargs)
        if stage == "implementer":
            interrupt()
    monkeypatch.setattr(store, "complete", stop)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    assert next(row for row in store.stages(JOB) if row.stage == "implementer").status == "completed"
    assert has_dispatch(store) and "git_timeout" not in store.delivery(JOB)
    calls = list(delivery[3].calls)
    for _ in range(2):
        assert submit(delivery)["error_code"] == DRAIN and delivery[3].calls == calls
    assert has_dispatch(store) and store.interrupted_items(JOB) == []
    factory = Delivery(delivery[-1], "demo", delivery[2])
    with pytest.raises(ConfigError, match="expected interrupted work"):
        factory.reconcile_interrupted(JOB, attest(factory.reconcile_interrupted(JOB)))


def test_enrolled_path_refusal_repeats_until_the_file_is_removed(autofix):
    factory, _, scm, agents, _ = autofix
    factory.p.initial_max_repairs = 5
    factory.policy.max_outstanding = 1
    _, number = ready(autofix, discover_one(autofix))
    factory.p.publication = "dry-run"
    agents.hooks["implementer"] = lambda workspace: (workspace / "outside.txt").write_text("outside\n")
    failed = factory.c.submit("demo", number)
    assert failed["error_code"] == "PathNotAllowed", failed
    calls = list(agents.calls)
    again = factory.c.submit("demo", number)
    assert again["error_code"] == "PathNotAllowed" and agents.calls == calls, again
    assert "interrupted_items" not in again and author_commits(again) == 0
    (Path(failed["workspace"]) / "outside.txt").unlink()
    result = factory.c.submit("demo", number)
    assert result["status"] == "dry-run" and agents.calls == calls + ["diff_reviewer"], result
    assert author_commits(result) == 1 and scm.pushes == 0
    assert result["initial_repair"]["receipts"] == [] and result["initial_repair"]["limit"] == 5


def test_factory_refusal_after_git_returned_clears_the_marker(delivery):
    prepare(delivery, "enrolled")
    delivery[3].hooks["implementer"] = new_head
    failed = submit(delivery)
    assert failed["error_code"] == "HeadMismatch", failed
    assert "git_timeout" not in delivery[1].delivery(JOB) and "interrupted_items" not in failed
    calls = list(delivery[3].calls)
    assert submit(delivery)["error_code"] == "HeadMismatch" and delivery[3].calls == calls


@MODES
def test_undecodable_diff_does_not_loop_through_drains(delivery, mode):
    prepare(delivery, mode)
    delivery[3].hooks["implementer"] = lambda workspace: (workspace / "latin.txt").write_bytes(b"caf\xe9\n")
    for _ in range(2):
        failed = submit(delivery)
        assert failed["error_code"] == "UnicodeDecodeError", failed
        assert "git_timeout" not in delivery[1].delivery(JOB) and "interrupted_items" not in failed
    assert delivery[3].calls == ["planner", "plan_reviewer", "implementer"]


@MODES
def test_timeout_replaces_only_this_windows_marker(delivery, expire, mode):
    prepare(delivery, mode)
    failed = interrupt_commit(delivery, expire)
    marker = failed["git_timeout"]
    assert set(marker) == {"run_id", "operation", "at"} and marker["operation"] == "commit"
    assert failed["interrupted_items"] == [{"git": True, "run_id": marker["run_id"], "operation": "commit"}]
    assert delivery[1].delivery(JOB)["git_timeout"] == marker


def test_later_timeout_supersedes_a_crashed_windows_marker(delivery, expire, monkeypatch):
    delivery[3].hooks["implementer"] = lambda workspace: expire("commit", stop=interrupt)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    first = delivery[1].delivery(JOB)["git_timeout"]
    assert first["pending"]
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted(JOB))

    def leased_poll(self, issue, data):
        # Stands in for legacy Autofix polling, which reads the checkout under the lease.
        if self.store.db.execute("SELECT 1 FROM leases").fetchone():
            self._head(Path(data["workspace"]))
        return False
    monkeypatch.setattr(Delivery, "_legacy_poll", leased_poll)
    expire("rev-parse")
    with pytest.raises(GitTimeout):
        submit(delivery)
    second = delivery[1].delivery(JOB)["git_timeout"]
    assert second["superseded"] == [first] and second["run_id"] != first["run_id"]
    assert "pending" not in second
    with pytest.raises(ConfigError, match="manifest changed"):
        factory.reconcile_interrupted(JOB, manifest)
    reconcile_delivery(delivery)
    assert submit(delivery)["status"] == "dry-run"
