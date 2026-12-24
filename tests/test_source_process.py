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


def child_run(env, state):
    os.setpgid(0, 0)
    env = restart(env)
    original, popen = Delivery._initial_workspace, subprocess.Popen

    def check(self, data):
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
        return original(self, data)

    Delivery._initial_workspace = check
    try:
        submit(env)
    except StateReconciliationError as exc:
        assert "GitFailed" in str(exc) and "exit -9" in str(exc)
        assert isinstance(exc.__cause__, sqlite3.IntegrityError)
        return
    raise AssertionError("expected coordinator death or unconfirmed failure recording")


@contextmanager
def live_filter(env, state):
    env[1].close()
    child = os.fork()
    if child == 0:
        try:
            child_run(env, state)
        except BaseException:
            os.write(2, traceback.format_exc().encode())
            os._exit(1)
        os._exit(0)

    status = []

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

    try:
        wait_for(lambda: reaped() or (len(list(live_pids())) == 2 and (state / "command").exists()))
        assert not status
        git_pid, cwd, command = json.loads((state / "command").read_text())
        filter_pid = int((state / "pid").read_text())
        assert list(live_pids()) == [filter_pid, git_pid]
        assert os.getpgid(filter_pid) == os.getpgid(git_pid) == child
        before = durable(env)
        marker = before[0]["git_timeout"]
        assert marker == json.loads((state / "marker").read_text())
        assert marker["pending"] is True and marker["operation"] == "source-check" and marker["run_id"]
        assert cwd == before[0]["workspace"]
        assert command == ["git", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
                           "status", "--porcelain", "--untracked-files=all"]
        yield child, git_pid, filter_pid, before, reaped, status
    finally:
        try:
            if not reaped():
                try:
                    os.kill(child, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        finally:
            (state / "release").touch()
            try:
                wait_for(lambda: reaped() and not list(live_pids()), 3)
            except AssertionError:
                for pid in live_pids():
                    try:
                        if os.getpgid(pid) == child:
                            os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                wait_for(lambda: reaped() and not list(live_pids()), 2)
                raise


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
    with live_filter(env, tmp_path) as (child, git_pid, pid, before, reaped, status):
        snapshot = tables(env)
        assert [row["stage"] for row in before[1] if row["status"] == "completed"] == ROLES[:n]
        assert [row["stage"] for row in before[2]] == ROLES[:n]
        assert running(pid) and running(git_pid) and os.getpgid(git_pid) == child
        os.kill(child if victim == "coordinator" else git_pid, signal.SIGKILL)
        wait_for(reaped)
        if victim == "coordinator":
            assert status == [-signal.SIGKILL] and running(git_pid)
            with sqlite3.connect(env[0].state_db) as db:
                db.execute("UPDATE leases SET expires=0 WHERE job_id=?", (JOB,))
        else:
            assert status == [0] and not running(git_pid)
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
        with live_filter(env, tmp_path) as (child, git_pid, pid, before, reaped, status):
            raise AssertionError("deliberate interruption")
    assert status == [-signal.SIGKILL] and not running(git_pid) and not running(pid)
    with pytest.raises(ChildProcessError):
        os.waitpid(child, os.WNOHANG)
