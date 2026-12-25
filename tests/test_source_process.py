"""Kill only the coordinator or its checkout Git while a real clean filter is writing."""
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
import traceback
from contextlib import contextmanager
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import StateReconciliationError
from oh_factory.scm import git
from test_delivery import delivery, enable, submit  # noqa: F401
from test_failure_recording import tables
from test_feedback import restart
from test_git_drain import DRAIN, FILTER, JOB, running
from test_source_check import PLATFORM, ROLES, aborted, durable, enrol
from test_source_continuation import kept


def wait_for(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {predicate}")
        time.sleep(.01)


def child_run(env, state, method, skip):
    env = restart(env)
    original, popen = getattr(Delivery, method), subprocess.Popen
    seen = 0

    def check(self, data, *args, **kwargs):
        nonlocal seen
        seen += 1
        if seen <= skip:
            return original(self, data, *args, **kwargs)
        workspace = Path(data["workspace"])
        script = state / "filter.py"
        script.write_text(FILTER)
        command = shlex.join([sys.executable, "-I", "-S", str(script), str(state)])
        git(workspace, "config", "filter.slow.clean", f"exec {command} 2>/dev/null")
        (workspace / ".git/info/attributes").write_text("README filter=slow\n")
        os.utime(workspace / "README", (1, 1))
        (state / "marker").write_text(json.dumps(data["git_timeout"]))

        def spawn(args, *a, **kw):
            proc = popen(args, *a, **kw)
            if "status" in args:
                record = state / "command.tmp"
                record.write_text(json.dumps([proc.pid, str(kw["cwd"]), args]))
                record.rename(state / "command")
            return proc
        subprocess.Popen = spawn
        store, save = self.store, self.store.save_delivery

        def rollback(*args, **kwargs):
            with (state / "writes").open("a") as log:
                log.write(args[1].get("error_code", "unexpected") + "\n")
            return aborted(store, "deliveries", lambda: save(*args, **kwargs), "recorder rollback")
        store.save_delivery = rollback
        return original(self, data, *args, **kwargs)

    setattr(Delivery, method, check)
    try:
        submit(env)
    except StateReconciliationError as exc:
        assert "GitFailed" in str(exc) and "exit -9" in str(exc)
        assert isinstance(exc.__cause__, sqlite3.IntegrityError)
        return
    raise AssertionError("expected coordinator death or unconfirmed failure recording")


@contextmanager
def live_filter(env, state, *, method="_initial_workspace", operation="source-check", skip=0):
    env[1].close()
    child = os.fork()
    if child == 0:
        try:
            os.setpgid(0, 0)
            (state / "isolated").touch()
            wait_for((state / "go").exists)
            child_run(env, state, method, skip)
        except BaseException:
            os.write(2, traceback.format_exc().encode())
            os._exit(1)
        os._exit(0)

    status = []

    def stopped():
        # Observe without reaping: macOS Python has no os.waitid, and running() counts zombies there.
        return subprocess.check_output(["ps", "-o", "stat=", "-p", str(child)],
                                       text=True, timeout=2).strip().startswith("Z")

    def reaped():
        if not status:
            pid, result = os.waitpid(child, os.WNOHANG)
            if pid:
                status.append(os.waitstatus_to_exitcode(result))
        return bool(status)

    def live_pids():
        # A disappearing process group alone does not establish that a PID has exited.
        for name in ("pid", "git"):
            path = state / name
            value = path.read_text() if path.exists() else ""
            if value and running(int(value)):
                yield int(value)

    isolated = completed = False
    try:
        wait_for(lambda: stopped() or (state / "isolated").exists())
        assert not stopped() and os.getpgid(child) == child
        isolated = True
        (state / "go").touch()
        wait_for(lambda: len(list(live_pids())) == 2 and (state / "command").exists())
        git_pid, cwd, command = json.loads((state / "command").read_text())
        filter_pid = int((state / "pid").read_text())
        assert list(live_pids()) == [filter_pid, git_pid]
        assert os.getpgid(filter_pid) == os.getpgid(git_pid) == child
        before = durable(env)
        marker = before[0]["git_timeout"]
        assert marker == json.loads((state / "marker").read_text())
        assert marker["pending"] is True and marker["operation"] == operation and marker["run_id"]
        assert cwd == before[0]["workspace"]
        assert command == ["git", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
                           "status", "--porcelain", "--untracked-files=all"]
        yield child, git_pid, filter_pid, before, stopped, status
        completed = True
    finally:
        try:
            # Only cleanup reaps the leader, so it still pins the group ID here even after it exits.
            if isolated and not completed:
                os.killpg(child, signal.SIGKILL)
            else:
                os.kill(child, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # macOS refuses to signal a group that holds only zombies.
        finally:
            (state / "release").touch()
            wait_for(lambda: reaped() and not list(live_pids()) and
                     (not isolated or not group_alive(child)))


def prepare(env, monkeypatch, n):
    original = Delivery._source_check

    def stop(self, data, lease):
        if len(env[3].calls) == n:
            raise KeyboardInterrupt
        return original(self, data, lease)
    with monkeypatch.context() as patch:
        patch.setattr(Delivery, "_source_check", stop)
        with pytest.raises(KeyboardInterrupt):
            submit(env)
    assert env[3].calls == ROLES[:n]


@PLATFORM
@pytest.mark.parametrize("n", [1, 2], ids=ROLES[1:3])
@pytest.mark.parametrize("victim", ["coordinator", "git"])
def test_source_filter_survives(delivery, monkeypatch, tmp_path, platform, n, victim):
    env = enrol(delivery, platform)
    enable(env)
    prepare(env, monkeypatch, n)
    with live_filter(env, tmp_path) as (child, git_pid, pid, before, stopped, status):
        snapshot = tables(env)
        assert [row["stage"] for row in before[1] if row["status"] == "completed"] == ROLES[:n]
        assert [row["stage"] for row in before[2]] == ROLES[:n]
        assert running(pid) and running(git_pid) and os.getpgid(git_pid) == child
        os.kill(child if victim == "coordinator" else git_pid, signal.SIGKILL)
        wait_for(stopped)
        if victim == "coordinator":
            assert running(git_pid)
            with sqlite3.connect(env[0].state_db) as db:
                db.execute("UPDATE leases SET expires=0 WHERE job_id=?", (JOB,))
        else:
            assert not running(git_pid)
            assert (tmp_path / "writes").read_text() == "GitFailed\n"
        assert tables(env) == snapshot
        env = restart(env)
        workspace = Path(before[0]["workspace"])
        with monkeypatch.context() as patch:
            run = subprocess.run

            def watch(command, *args, **kw):
                if command[0] == "git" and Path(kw.get("cwd") or ".") == workspace:
                    pytest.fail(f"successor ran {command}")
                return run(command, *args, **kw)
            patch.setattr(subprocess, "run", watch)
            assert running(pid)
            assert env[-1].tick("demo", env[2])["error_code"] == DRAIN
            assert submit(env)["error_code"] == DRAIN
            assert running(pid) and env[3].calls == ROLES[:n]
            assert env[2].pushes == env[2].creates == env[2].updates == 0
            assert durable(env)[0]["git_timeout"] == before[0]["git_timeout"]
    assert status == [-signal.SIGKILL if victim == "coordinator" else 0]
    assert not running(pid) and not running(git_pid)
    late = (workspace / "late.txt").rename(tmp_path / "preserved-late.txt")
    assert late.read_text() == "late write"
    (workspace / ".git/index.lock").unlink(missing_ok=True)
    reconcile_delivery(env)
    assert durable(env)[1:] == before[1:]
    result = submit(env)
    assert result["status"] == "published" and env[3].calls == ROLES
    after = durable(env)
    kept(before, after)
    assert [row["stage"] for row in after[2]] == ROLES
    assert result["recoveries"][-1]["git_timeout"] == before[0]["git_timeout"]
    assert submit(env)["status"] == "published" and env[3].calls == ROLES
    assert (env[2].pushes, env[2].creates, env[2].updates) == (1, 1, 0)
    assert durable(env)[1:] == after[1:]
    env[1].close()


def test_assertion_reaps_coordinator_and_drains_filter(delivery, monkeypatch, tmp_path):
    env = enrol(delivery)
    prepare(env, monkeypatch, 1)
    with pytest.raises(AssertionError, match="deliberate interruption"):
        with live_filter(env, tmp_path) as (child, git_pid, pid, before, stopped, status):
            raise AssertionError("deliberate interruption")
    assert status == [-signal.SIGKILL] and not running(git_pid) and not running(pid)
    with pytest.raises(ChildProcessError):
        os.waitpid(child, os.WNOHANG)


@pytest.mark.parametrize("exited", [False, True], ids=["before-exit", "after-exit"])
def test_late_failure_kills_filter_that_ignores_release(delivery, monkeypatch, tmp_path, exited):
    env = enrol(delivery)
    prepare(env, monkeypatch, 1)
    # The real filter publishes both PIDs, then waits only for a rescue the fixture never sends.
    delayed = FILTER.replace('"release"', '"rescue"').replace("+ 60", "+ 15")
    assert '"release"' not in delayed and '"rescue"' in delayed and "+ 15" in delayed
    monkeypatch.setitem(globals(), "FILTER", delayed)
    owned = []
    try:
        with pytest.raises(AssertionError, match="late forced failure"):
            with live_filter(env, tmp_path) as (child, git_pid, pid, before, stopped, status):
                owned += [child, git_pid, pid]
                if exited:
                    os.kill(child, signal.SIGKILL)
                    wait_for(stopped)
                    assert running(git_pid) and running(pid)
                raise AssertionError("late forced failure")
        assert status == [-signal.SIGKILL] and not running(git_pid) and not running(pid)
        assert not group_alive(child)
        assert not (Path(before[0]["workspace"]) / "late.txt").exists()
        with pytest.raises(ChildProcessError):
            os.waitpid(child, os.WNOHANG)
    finally:
        (tmp_path / "rescue").touch()
        if owned:
            wait_for(lambda: not any(map(running, owned[1:])) and not group_alive(owned[0]))


def test_interruption_before_pid_publication(delivery, monkeypatch, tmp_path):
    env = enrol(delivery)
    prepare(env, monkeypatch, 1)
    # Hold the real filter before either PID file exists, even through normal release.
    monkeypatch.setitem(globals(), "FILTER", """
import sys, time
from pathlib import Path
state = Path(sys.argv[1])
sys.stdin.buffer.read()
(state / "started").touch()
deadline = time.monotonic() + 15
while not (state / "rescue").exists() and time.monotonic() < deadline:
    time.sleep(.01)
""")
    exists = Path.exists
    group = []

    def interrupt(path):
        if path == tmp_path / "pid" and not group and exists(tmp_path / "started") and exists(tmp_path / "command"):
            git_pid = json.loads((tmp_path / "command").read_text())[0]
            group.append(os.getpgid(git_pid))
            assert not exists(path) and not exists(tmp_path / "git")
            marker = durable(env)[0]["git_timeout"]
            assert marker == json.loads((tmp_path / "marker").read_text())
            assert marker["pending"] is True and marker["operation"] == "source-check" and marker["run_id"]
            raise AssertionError("before PID publication")
        return exists(path)

    monkeypatch.setattr(Path, "exists", interrupt)
    try:
        with pytest.raises(AssertionError, match="before PID publication"):
            with live_filter(env, tmp_path):
                pytest.fail("filter published PIDs")
        assert not group_alive(group[0])
        with pytest.raises(ChildProcessError):
            os.waitpid(group[0], os.WNOHANG)
    finally:
        (tmp_path / "rescue").touch()
        if group:
            wait_for(lambda: not group_alive(group[0]))


def group_alive(group):
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # macOS reports unreaped zombies this way; keep waiting for them.
    if not Path("/proc/self").exists():
        return True
    # Orphan zombies in containers cannot execute and may have no init reaper.
    rows = subprocess.check_output(["ps", "-axo", "pgid=,stat="], text=True, timeout=2)
    return any(int(pid) == group and not status.startswith("Z")
               for pid, status in map(str.split, rows.splitlines()))
