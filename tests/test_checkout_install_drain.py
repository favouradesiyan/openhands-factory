"""Receipt-backed verification at the canonical checkout path (#26)."""
import subprocess
import threading
import time
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import ConfigError, StageBlocked
from oh_factory.scm import GitTimeout, git
from oh_factory.state import StateStore
from test_autofix import autofix, discover_one, ready
from test_autofix_recovery import advance_fixture_base
from test_baseline_drain import kill_git
from test_delivery import delivery, new_head, submit
from test_git_drain import (DRAIN, JOB, expire, helper, prepared, record_clones, replacing,
                            time_out_replacement)
from test_gitlab_recovery_boundaries import bound
from test_lease_ownership import snapshot
from test_lease_recovery import attest
from test_post_author_drain import interrupt, kill_fork, pending

INSTALL = "checkout-install"


def start(autofix, budget=0):
    f = autofix[0]
    f.p.initial_max_repairs = budget
    f.policy.max_outstanding = 1
    _, number = ready(autofix, discover_one(autofix))
    return number, f"demo:issue-{number}"


def canonical(store, job):
    def matches(cwd):
        data = store.delivery(job)
        return data and data.get("checkout_install") and cwd == Path(data["workspace"])
    return matches


def reconcile(f, job, marker=None):
    owner = Delivery(f.c, "demo", f.c.scms["demo"])
    plan = owner.reconcile_interrupted(job)
    if marker:
        assert plan["items"] == [{"git": True, "operation": INSTALL, "run_id": marker["run_id"]}]
    with pytest.raises(ConfigError, match="explicit evidence"):
        owner.reconcile_interrupted(job, plan)
    owner.reconcile_interrupted(job, attest(plan))
    return f.store.delivery(job)


def configure(helper, path):
    helper.configure(path, git(path, "show", "HEAD:README") + "\n")


def stop_at_rename(f, monkeypatch, original=None):
    rename = Path.rename

    def stop(source, target):
        if source == original:
            interrupt()
        moved = rename(source, target)
        if original is None and "-checkout-" in source.name:
            interrupt()
        return moved

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", stop)
        with pytest.raises(KeyboardInterrupt):
            f.c.tick("demo")


@pytest.mark.parametrize("window,budget", [("installed", 0), ("installed", 5), ("original", 0), ("restored", 0)])
def test_killed_coordinator_leaves_only_filter_alive(autofix, helper, tmp_path, monkeypatch, expire, window, budget):
    f, _, scm, agents, _ = autofix
    if window == "installed":
        number, job = start(autofix, budget)
        stop_at_rename(f, monkeypatch)
        path = Path(f.store.delivery(job)["workspace"])
    else:
        stopped, path, _ = replacing(autofix, monkeypatch)
        job = stopped["job_id"]
        number = int(job.rsplit("-", 1)[1])
        if window == "original":
            stop_at_rename(f, monkeypatch, path)
        else:
            f = time_out_replacement(autofix, expire, monkeypatch, path, job, parked=True)
    receipt = f.store.delivery(job)["checkout_install"]
    configure(helper, path.with_name(receipt["name"] + "-previous") if window == "restored" else path)
    c = f.c

    def run():
        c.store = StateStore(c.config.state_db)
        return c.submit("demo", number)

    kill_fork(f.store, helper, run)
    c.store = f.store = store = StateStore(c.config.state_db)
    kill_git(helper, tmp_path)
    deadline = time.monotonic() + 10
    while helper.git_alive() and time.monotonic() < deadline:
        time.sleep(.01)
    assert helper.alive() and not helper.git_alive()
    with store.db:
        store.db.execute("UPDATE leases SET expires=0")
    calls = list(agents.calls)
    with monkeypatch.context() as patch:
        clones = record_clones(scm, patch)
        patch.setattr(Path, "rename", lambda *args: pytest.fail("rename beside live filter"))
        tick = c.tick("demo")
        blocked = c.submit("demo", number)
        assert agents.calls == calls and not clones and scm.pushes == 0 and helper.alive()
        assert tick["error_code"] == blocked["error_code"] == DRAIN
    saved = store.delivery(job)
    assert pending(saved, INSTALL) and saved["checkout_install"] == receipt
    helper.release()
    (path / "late.txt").rename(tmp_path / "preserved-late.txt")
    (path / ".git" / "index.lock").unlink(missing_ok=True)
    reconcile(f, job, saved["git_timeout"])
    result = c.submit("demo", number)
    assert result["status"] == "published" and result["job_id"] == job and scm.pushes == 1
    assert result["recoveries"][-1]["git_timeout"] == saved["git_timeout"]
    for data in (saved, result):
        assert data.get("initial_repair", {}).get("limit", 0) == budget
        assert data.get("initial_repair", {}).get("receipts", []) == []
    if window != "installed":
        backup, = map(Path, result["previous_checkouts"])
        assert git(backup, "rev-parse", "HEAD") == stopped["reviewed_sha"]
        assert (backup / "notes.txt").read_text() == "private note"
    store.close()


def auth_retry(autofix, expire, monkeypatch, budget):
    f, _, scm, _, _ = autofix
    number, job = start(autofix, budget)
    expire("status", when=prepared(f.store, job))
    failed = f.c.submit("demo", number)
    assert failed["error_code"] == "GitTimeout" and failed["checkout_install"]["unverified"]

    def refuse(*args):
        raise StageBlocked("clone denied", "SCMAuthRequired")

    with monkeypatch.context() as patch:
        patch.setattr(scm, "checkout", refuse)
        denied = f.c.submit("demo", number)
    assert denied["error_code"] == "SCMAuthRequired" and not denied.get("auth_recovery")
    return number, job


def foreign_head(autofix):
    _, _, scm, agents, _ = autofix
    agents.hooks["diff_reviewer"] = lambda path: setattr(scm, "remote", git(path, "rev-parse", "HEAD"))


def assert_foreign(result, scm):
    assert result["error_code"] == "HeadMismatch" and result["auth_recovery"]
    assert scm.remote == result["reviewed_sha"] and not result.get("publication_intent")
    assert scm.pushes == scm.creates == 0


@pytest.mark.parametrize("budget", [0, 5])
@pytest.mark.parametrize("foreign", [True, False])
@pytest.mark.parametrize("timeout", [True, False])
def test_resumed_install_keeps_auth_evidence(autofix, expire, monkeypatch, budget, foreign, timeout):
    f, _, scm, _, _ = autofix
    number, job = auth_retry(autofix, expire, monkeypatch, budget)
    opened = []

    def stop():
        data = f.store.delivery(job)
        assert pending(data, INSTALL) and data["auth_recovery"]
        opened.append(data["git_timeout"]["run_id"])
        if not timeout:
            interrupt()

    expire("status", when=canonical(f.store, job), stop=stop)
    if timeout:
        failed = f.c.submit("demo", number)
        assert failed["error_code"] == "GitTimeout" and failed["auth_recovery"]
        marker = f.store.delivery(job)["git_timeout"]
        assert marker["operation"] == "status" and marker["run_id"] != opened[0]
        assert set(marker) == {"operation", "run_id", "at"}
    else:
        with pytest.raises(KeyboardInterrupt):
            f.c.submit("demo", number)
        assert pending(f.store.delivery(job), INSTALL)
    blocked = f.c.submit("demo", number)
    assert blocked["error_code"] == DRAIN and blocked["auth_recovery"]
    assert reconcile(f, job)["auth_recovery"]
    if foreign:
        foreign_head(autofix)
    result = f.c.submit("demo", number)
    if foreign:
        assert_foreign(result, scm)
    else:
        assert result["status"] == "published" and "auth_recovery" not in result
        assert scm.pushes == scm.creates == 1


def test_failed_auth_save_precedes_install(autofix, expire, monkeypatch):
    f = autofix[0]
    number, job = auth_retry(autofix, expire, monkeypatch, 0)
    before = f.store.delivery(job)
    save = f.store.save_delivery

    def fail(key, data, **kwargs):
        if key == job and data.get("auth_recovery"):
            raise OSError("auth save failed")
        return save(key, data, **kwargs)

    monkeypatch.setattr(f.store, "save_delivery", fail)
    monkeypatch.setattr(Delivery, "_install_checkout", lambda *args: pytest.fail("installation started"))
    with pytest.raises(OSError, match="auth save failed"):
        f.c.submit("demo", number)
    assert f.store.delivery(job) == before


@pytest.mark.parametrize("route", ["direct", "gate", "fingerprint"])
def test_auth_preflight_timeout(autofix, monkeypatch, expire, route):
    f, _, scm, _, _ = autofix
    stopped, path, _ = replacing(autofix, monkeypatch)
    job = stopped["job_id"]
    number = int(job.rsplit("-", 1)[1])
    expire("status", when=lambda cwd: cwd == path)
    with pytest.raises(GitTimeout):
        f.c.submit("demo", number)
    assert f.store.delivery(job)["error_code"] == "SCMAuthRequired"
    if route == "gate":
        assert f.c.submit("demo", number)["auth_recovery"]
    assert reconcile(f, job)["auth_recovery"]
    if route == "fingerprint":
        # Model a retained attestation with an auth error, before the gate can archive it.
        data = f.store.delivery(job)
        data.pop("auth_recovery")
        data["error_code"] = "SCMAuthRequired"
        f.store.save_delivery(job, data)
        expire("symbolic-ref", when=lambda cwd: cwd == path)
        with pytest.raises(GitTimeout):
            f.c.submit("demo", number)
        assert f.store.delivery(job)["git_timeout"]["operation"] == "symbolic-ref"
        assert reconcile(f, job)["auth_recovery"]
    stale = f.c.submit("demo", number)
    assert stale["error_code"] == "StaleVerification" and stale["auth_recovery"] and scm.pushes == 0
    foreign_head(autofix)
    assert_foreign(f.c.submit("demo", number), scm)


@pytest.mark.parametrize("budget", [0, 5])
def test_refresh_with_receipt(autofix, expire, budget):
    f, _, scm, agents, base = autofix
    number, job = start(autofix, budget)
    expire("status", when=canonical(f.store, job), stop=interrupt)
    with pytest.raises(KeyboardInterrupt):
        f.c.submit("demo", number)
    advance_fixture_base(base)
    with pytest.raises(StageBlocked) as stale:
        f.c.submit("demo", number)
    assert stale.value.code == "StaleVerification" and pending(f.store.delivery(job), INSTALL)
    assert f.discover()["attempts"] == 1
    reconcile(f, job)
    calls = list(agents.calls)
    if budget:
        for code in ("InitialRepairConflict", "StaleVerification", "InitialRepairConflict"):
            assert f.c.submit("demo", number)["error_code"] == code
            assert agents.calls == calls and scm.pushes == 0
    else:
        result = f.c.submit("demo", number)
        assert result["status"] == "published" and result["base_sha"] == git(base, "rev-parse", "HEAD")
        assert scm.pushes == 1


def interrupted(delivery, expire):
    expire("status", when=canonical(delivery[1], JOB), stop=interrupt)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    data = delivery[1].delivery(JOB)
    assert pending(data, INSTALL)
    return Path(data["workspace"])


def test_ordinary_resume_requires_submit_and_matching_fingerprint(delivery, expire, monkeypatch):
    _, store, scm, agents, c = delivery
    path = interrupted(delivery, expire)
    with monkeypatch.context() as patch:
        run = subprocess.run

        def observe(command, *args, **kwargs):
            assert Path(kwargs.get("cwd") or ".") != path
            return run(command, *args, **kwargs)

        patch.setattr(subprocess, "run", observe)
        assert submit(delivery)["error_code"] == DRAIN
    reconcile_delivery(delivery)
    assert "auth_recovery" not in store.delivery(JOB)
    assert c.tick("demo", scm) is None and not agents.calls
    late = path / "late.txt"
    late.write_text("late")
    assert submit(delivery)["error_code"] == DRAIN and not agents.calls
    late.unlink()
    assert submit(delivery)["status"] == "dry-run"


@pytest.mark.parametrize("change,code", [("move", "GitFailed"), ("branch", "HeadMismatch")])
def test_reconcile_requires_saved_checkout(delivery, expire, change, code):
    path = interrupted(delivery, expire)
    owner = Delivery(delivery[-1], "demo", delivery[2])
    plan = attest(owner.reconcile_interrupted(JOB))
    if change == "move":
        path.rename(path.with_name("moved"))
    else:
        git(path, "switch", "-c", "other")
    before = snapshot(delivery[1])
    with pytest.raises(StageBlocked) as refused:
        owner.reconcile_interrupted(JOB, plan)
    assert refused.value.code == code and snapshot(delivery[1]) == before


@pytest.mark.parametrize("missing", [True, False])
def test_gitlab_tick_requires_checkout_source_after_drain(bound, expire, missing):
    f, _, scm, agents, _ = bound
    number, job = start(bound)
    expire("status", when=canonical(f.store, job), stop=interrupt)
    with pytest.raises(KeyboardInterrupt):
        f.c.submit("demo", number)
    saved = f.store.delivery(job)
    source = saved["checkout_install"]["checkout_source"]
    assert source["destination"] == scm.canonical_repo
    data = reconcile(f, job)
    assert data["checkout_install"]["checkout_source"] == source
    if missing:
        del data["checkout_install"]["checkout_source"]
        f.store.save_delivery(job, data)
        calls = list(agents.calls)
        with pytest.raises(StageBlocked) as refused:
            f.c.submit("demo", number)
        assert refused.value.code == "CheckoutSourceUnverified" and agents.calls == calls and scm.pushes == 0
    else:
        result = f.c.tick("demo")
        assert result["status"] == "published" and result["checkout_source"] == source
        assert result["job_id"] == job and scm.pushes == 1


@pytest.mark.parametrize("opening", [True, False])
@pytest.mark.parametrize("committed", [True, False])
def test_marker_save_failure(delivery, monkeypatch, opening, committed):
    store = delivery[1]
    save, run = store.save_delivery, subprocess.run
    opened, failed, commands = [], [], []

    def fail(job, data, **kwargs):
        if pending(data, INSTALL):
            opened.append(data["git_timeout"]["run_id"])
        if opened and not failed and pending(data, INSTALL) == opening:
            failed.append(True)
            if committed:
                save(job, data, **kwargs)
            raise OSError("fixture disk full")
        return save(job, data, **kwargs)

    def observe(command, *args, **kwargs):
        if opened:
            commands.append(command)
        return run(command, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "save_delivery", fail)
        patch.setattr(subprocess, "run", observe)
        result = submit(delivery)
    assert failed and result["error_code"] == "OSError" and not delivery[3].calls
    if opening:
        assert not commands and "git_timeout" not in store.delivery(JOB)
    else:
        assert commands and pending(store.delivery(JOB), INSTALL)
        assert submit(delivery)["error_code"] == DRAIN
        reconcile_delivery(delivery)
    assert submit(delivery)["status"] == "dry-run"


def test_lost_lease_leaves_install_marked(delivery, monkeypatch):
    store = delivery[1]
    save = store.save_delivery

    def lose(job, data, **kwargs):
        save(job, data, **kwargs)
        if pending(data, INSTALL):
            with store.db:
                store.db.execute("UPDATE leases SET expires=0")
            assert store.claim(JOB, "successor", 3600)

    with monkeypatch.context() as patch:
        patch.setattr(store, "save_delivery", lose)
        with pytest.raises(StageBlocked) as lost:
            submit(delivery)
    assert lost.value.code == "LeaseLost" and pending(store.delivery(JOB), INSTALL)
    store.release(JOB, "successor")
    assert submit(delivery)["error_code"] == DRAIN and not delivery[3].calls


def test_permission_error_keeps_marker(delivery, expire):
    def deny():
        raise PermissionError("cannot launch Git")

    expire("status", when=canonical(delivery[1], JOB), stop=deny)
    assert submit(delivery)["error_code"] == "PermissionError"
    assert pending(delivery[1].delivery(JOB), INSTALL)
    assert submit(delivery)["error_code"] == DRAIN and not delivery[3].calls


def test_signal_killed_git_on_resumed_install(autofix, helper, tmp_path, monkeypatch):
    f = autofix[0]
    number, job = start(autofix)
    stop_at_rename(f, monkeypatch)
    path = Path(f.store.delivery(job)["workspace"])
    configure(helper, path)
    watcher = threading.Thread(target=kill_git, args=(helper, tmp_path), daemon=True)
    watcher.start()
    with pytest.raises(StageBlocked) as killed:
        f.c.submit("demo", number)
    watcher.join(30)
    assert not watcher.is_alive() and killed.value.code == "GitFailed"
    assert helper.alive() and not helper.git_alive() and pending(f.store.delivery(job), INSTALL)
    assert f.c.submit("demo", number)["error_code"] == DRAIN and helper.alive()
    helper.release()
    (path / "late.txt").rename(tmp_path / "preserved-late.txt")
    (path / ".git" / "index.lock").unlink(missing_ok=True)
    assert "auth_recovery" not in reconcile(f, job)
    assert f.c.tick("demo")["status"] == "published"


@pytest.mark.parametrize("change,code", [("dirty", "DirtyWorkspace"), ("head", "HeadMismatch"),
                                         ("config", "GitFailed"), ("absent", "CheckoutRecoveryRequired"),
                                         ("symlink", "HeadMismatch")])
def test_invalid_installed_checkout(autofix, monkeypatch, change, code):
    f = autofix[0]
    number, job = start(autofix)
    stop_at_rename(f, monkeypatch)
    path = Path(f.store.delivery(job)["workspace"])
    if change == "dirty":
        (path / "late.txt").touch()
    elif change == "head":
        new_head(path)
    elif change == "config":
        (path / ".git" / "config").write_text("[bad")
    else:
        moved = path.rename(path.with_name("moved"))
        if change == "symlink":
            path.symlink_to(moved, target_is_directory=True)
    save, markers = f.store.save_delivery, []

    def observe(key, data, **kwargs):
        if pending(data, INSTALL):
            markers.append(data["git_timeout"]["run_id"])
        return save(key, data, **kwargs)

    monkeypatch.setattr(f.store, "save_delivery", observe)
    with pytest.raises(StageBlocked) as refused:
        f.c.submit("demo", number)
    assert refused.value.code == code and "git_timeout" not in f.store.delivery(job)
    assert len(markers) == (change not in ("absent", "symlink"))


def test_restore_park_install_renames_are_unmarked(autofix, expire, monkeypatch):
    stopped, path, _ = replacing(autofix, monkeypatch)
    job = stopped["job_id"]
    f = time_out_replacement(autofix, expire, monkeypatch, path, job, parked=True)
    rename, moves = Path.rename, []

    def observe(source, target):
        if path in (source, target):
            assert not pending(f.store.delivery(job))
            moves.append("park" if source == path else "restore" if source.name.endswith("-previous") else "install")
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", observe)
    assert f.c.tick("demo")["status"] == "published"
    assert moves == ["restore", "park", "install"]


@pytest.mark.parametrize("preflight", [True, False])
def test_unmarked_original_without_receipt(autofix, monkeypatch, expire, preflight):
    f = autofix[0]
    stopped, path, clones = replacing(autofix, monkeypatch)
    job = stopped["job_id"]

    def matches(cwd):
        return cwd == path and bool(f.store.delivery(job).get("restart_checkout_sha")) != preflight

    expire("status", when=matches, stop=interrupt)
    with pytest.raises(KeyboardInterrupt):
        f.c.submit("demo", int(job.rsplit("-", 1)[1]))
    saved = f.store.delivery(job)
    assert not clones and "git_timeout" not in saved and "checkout_install" not in saved
    if not preflight:
        assert Delivery(f.c, "demo", autofix[2]).can_refresh_finding(saved)
        new_head(autofix[-1])
        assert f.discover()["attempts"] == 1
