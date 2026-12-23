"""Manual writer admission with real SQLite and credential-free executor doubles."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import reconcile_manual
from oh_factory import cli, manual
from oh_factory.config import load_config
from oh_factory.coordinator import Coordinator
from oh_factory.errors import ConfigError, StageBlocked, StateReconciliationError
from oh_factory.executors import StageResult
from oh_factory.state import StateStore
from test_resume import Scripted


@pytest.fixture
def job(mixed_config, fake_env):
    cfg = load_config(mixed_config)
    cfg.projects["demo"].stages = cfg.projects["demo"].stages[:1]
    store = StateStore(cfg.state_db)
    calls = []
    runner = Coordinator(cfg, store, Scripted(calls, {}).factory, env=fake_env)
    yield cfg, store, runner, Path(cfg.projects["demo"].workspace), calls
    store.close()


def run(runner, job="j"):
    return runner.run_job("demo", job, "task")[0]


def fail(runner):
    def constructor(*args):
        raise StageBlocked("constructor diagnostic", "ApiKeyMissing")
    runner.executor_factory = constructor
    assert run(runner).error_code == "ApiKeyMissing"


def attest(plan):
    plan.update(reason="fixture drain and historical path verified", worker_drain={
        "confirmed": True, "stopped_by": "pytest", "evidence": "coordinator and descendants stopped"})
    return plan


def test_reservations_and_reinspection(job, tmp_path, monkeypatch):
    cfg, store, runner, root, calls = job
    fail(runner)
    assert store.manual("j")["operation"]["attempt"] == 1
    before = store.manual_snapshot("j")
    plan = manual.reconcile(cfg, store, "demo", "j")
    assert plan["conversation_id"] is None and store.manual_snapshot("j") == before
    with pytest.raises(ConfigError), monkeypatch.context() as patch:
        patch.setattr(manual, "fingerprint", lambda *_: pytest.fail("no attestation"))
        manual.reconcile(cfg, store, "demo", "j", plan)
    attest(plan)
    for edit in ({"extra": 1}, {"version": True}, {"database": "other"},
                 {"operation": dict(plan["operation"], attempt=2)}):
        with pytest.raises(ConfigError):
            manual.reconcile(cfg, store, "demo", "j", {**plan, **edit})
    assert store.manual_snapshot("j") == before
    (root / "late").touch()
    with pytest.raises(ConfigError):
        manual.reconcile(cfg, store, "demo", "j", plan)
    old = reconcile_manual(cfg, store, findings="inspect retained edits")["receipt"]
    (root / "late").write_text("changed")
    before = store.manual_snapshot("j")
    with pytest.raises(StageBlocked, match="changed"):
        run(runner)
    assert store.manual_snapshot("j") == before
    link = tmp_path / "alias"
    link.symlink_to(root)
    (root / "child").mkdir()
    for path in (root, link, root / "child"):
        cfg.projects["demo"].workspace = str(path)
        with pytest.raises(StageBlocked, match="overlapping"):
            run(runner, "other")
        assert not store.job("other")
    cfg.projects["demo"].workspace = str(link)
    renewed = attest(manual.reconcile(cfg, store, "demo", "j"))
    new = manual.reconcile(cfg, store, "demo", "j", renewed)["receipt"]
    assert old != new
    with pytest.raises(ConfigError):
        manual.reconcile(cfg, store, "demo", "j", renewed)
    with monkeypatch.context() as patch:
        def preflight(*args):
            raise StageBlocked("login", "ACPAuthRequired")
        patch.setattr("oh_factory.coordinator.check_profile", preflight)
        assert run(runner).error_code == "ACPAuthRequired"
        assert store.manual("j")["receipt"] == new
    def execute(prompt, workspace, *args):
        assert "inspect retained edits" in prompt
        assert store.manual("j")["receipt"] is None
        assert store.manual("j")["operation"]["attempt"] == 2
        return StageResult("cid", "saved", {}, {"model": "new"})
    runner.executor_factory = lambda *a: SimpleNamespace(run_stage=execute)
    assert run(runner).output == "saved"
    state = store.manual("j")
    assert not state["operation"] and state["history"][-1]["consumed"] == new
    assert state["history"][0]["snapshot"]["stages"][0]["error"] == "constructor diagnostic"
    assert store.contributing_models("j", "implement") == [None, "new"]


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("method", ["start_attempt", "complete"])
def test_commit_boundary(job, monkeypatch, committed, method):
    cfg, store, runner, root, calls = job
    original_factory = runner.executor_factory
    runner.executor_factory = Scripted([], {"codex": [StageBlocked("no login", "ACPAuthRequired")]}).factory
    assert run(runner).error_code == "ACPAuthRequired"
    receipt = reconcile_manual(cfg, store)["receipt"]
    runner.executor_factory = original_factory
    original = getattr(store, method)
    def fault(*args, **kwargs):
        if committed:
            original(*args, **kwargs)
        raise OSError("lost acknowledgement")
    with monkeypatch.context() as patch:
        patch.setattr(store, method, fault)
        if method == "start_attempt" or committed:
            with pytest.raises(StateReconciliationError):
                run(runner)
        else:
            assert run(runner).error_code == "OSError"
    state = store.manual("j")
    if method == "start_attempt" and not committed:
        assert state["receipt"] == receipt and not state["operation"] and not calls
    elif method == "complete" and committed:
        assert not state["operation"] and run(runner).status == "completed" and len(calls) == 1
    else:
        assert state["operation"]["attempt"] == 2 and not state["receipt"]
        if method == "complete":
            assert "codex-output" in store.attempt_log("j", "implement")[-2]["detail"]
        with pytest.raises(StageBlocked, match="unsettled"):
            run(runner)


def test_lease_and_callback_fencing(job):
    cfg, store, runner, root, calls = job
    def execute(prompt, workspace, model, callback, persistence_dir):
        other = StateStore(cfg.state_db)
        try:
            for target in ("j", "other"):
                with pytest.raises(StageBlocked, match="active"):
                    run(Coordinator(cfg, other), target)
            with pytest.raises(StageBlocked, match="active"):
                manual.reconcile(cfg, other, "demo", "j")
            with other.db:
                other.db.execute("UPDATE leases SET owner='replacement'")
            callback("stale")
        finally:
            other.close()
    runner.executor_factory = lambda *a: SimpleNamespace(run_stage=execute)
    with pytest.raises(StageBlocked) as failure:
        run(runner)
    assert failure.value.code == "LeaseLost"
    assert store.stages("j")[0].conversation_id is None and store.manual("j")["operation"]
    assert store.owns("j", "replacement")
    with pytest.raises(StageBlocked):
        manual.reconcile(cfg, store, "demo", "j")


def test_retirement_with_displaced_root(job, tmp_path, monkeypatch):
    cfg, store, runner, root, calls = job
    fail(runner)
    reconcile_manual(cfg, store)
    before = store.manual_snapshot("j")
    root.rename(tmp_path / "moved")
    root.mkdir()
    with pytest.raises(StageBlocked):
        run(runner)
    with pytest.raises(StageBlocked):
        manual.reconcile(cfg, store, "demo", "j")
    root.rmdir()
    with monkeypatch.context() as patch:
        patch.setattr(manual, "identity", lambda *a: pytest.fail("retirement inspected root"))
        plan = attest(manual.reconcile(cfg, store, "demo", "j", retire=True))
        manual.reconcile(cfg, store, "demo", "j", plan)
    assert store.manual_snapshot("j") == before and store.manual("j")["retired"]
    with pytest.raises(ConfigError, match="retired"):
        run(runner)
    root.mkdir()
    runner.executor_factory = Scripted(calls, {}).factory
    assert run(runner, "new").status == "completed"


def test_legacy_quarantine(job):
    cfg, store, runner, root, calls = job
    for name in ("pending", "blocked"):
        store.seed_job(name, "demo", "task", [dict(stage="implement", role="implement", profile="codex")])
        store.start_attempt(name, "implement")
        store.stage_metadata(name, "implement", {"contributed": False})
        if name == "blocked":
            store.block(name, "implement", "ACPAuthRequired", "old")
    for name in ("fresh", "pending"):
        with pytest.raises(StageBlocked, match="legacy"):
            run(runner, name)
    plan = attest(manual.reconcile(cfg, store, "demo", "pending"))
    with pytest.raises(ConfigError, match="historical"):
        manual.reconcile(cfg, store, "demo", "pending", plan)
    reconcile_manual(cfg, store, "pending")
    with pytest.raises(StageBlocked, match="legacy"):
        run(runner, "pending")
    retired = attest(manual.reconcile(cfg, store, "demo", "blocked", retire=True))
    manual.reconcile(cfg, store, "demo", "blocked", retired)
    assert run(runner, "pending").attempts == 2 and calls == ["codex"]
    assert run(runner, "fresh").status == "completed"


def seed_legacy(store, *names):
    for name in names:
        store.seed_job(name, "demo", "task", [dict(stage="implement", role="implement", profile="codex")])
        store.start_attempt(name, "implement")
        store.block(name, "implement", "ACPAuthRequired", "old")


def test_shared_legacy_folder(job):
    cfg, store, runner, root, calls = job
    seed_legacy(store, "a", "b")
    before = store.manual_snapshot("b")
    reconcile_manual(cfg, store, "a")
    plan = attest(manual.reconcile(cfg, store, "demo", "b"))
    with pytest.raises(ConfigError, match="historical"):
        manual.reconcile(cfg, store, "demo", "b", plan)
    with pytest.raises(ConfigError, match="drain"):
        manual.reconcile(cfg, store, "demo", "b", {
            **plan, "historical_workspace": True, "worker_drain": {"confirmed": False}})
    assert not store.manual("b") and store.manual_snapshot("b") == before
    reconcile_manual(cfg, store, "b")
    assert store.manual("a")["receipt"] and store.manual("b")["receipt"]
    with pytest.raises(StageBlocked, match="overlapping"):
        run(runner, "fresh")
    assert not store.job("fresh")

    def edit(*args):
        (root / "retained").write_text("work")
        raise StageBlocked("turn failed", "ACPError")
    working = runner.executor_factory
    runner.executor_factory = lambda *a: SimpleNamespace(run_stage=edit)
    assert run(runner, "a").error_code == "ACPError"
    runner.executor_factory = working
    # A's open operation blocks B's dispatch and B's inspection.
    for blocked in (lambda: run(runner, "b"), lambda: manual.reconcile(cfg, store, "demo", "b")):
        with pytest.raises(StageBlocked, match="overlapping.*'a'"):
            blocked()
    reconcile_manual(cfg, store, "a")
    with pytest.raises(StageBlocked, match="changed"):
        run(runner, "b")
    assert not calls
    assert run(runner, "a").attempts == 3
    with pytest.raises(StageBlocked, match="overlapping"):
        run(runner, "fresh")
    reconcile_manual(cfg, store, "b")
    row = run(runner, "b")
    assert row.status == "completed" and row.attempts == 2
    history = store.manual("b")["history"]
    assert history[0]["snapshot"] == before and len([h for h in history if "manifest" in h]) == 2
    assert None in store.contributing_models("b", "implement")
    assert run(runner, "fresh").status == "completed"
    assert (root / "retained").read_text() == "work"


def test_shared_legacy_requires_exact_identity(job, tmp_path):
    cfg, store, runner, root, _ = job
    seed_legacy(store, "a", "b")
    middle = root / "middle"
    (middle / "child").mkdir(parents=True)
    cfg.projects["demo"].workspace = str(middle)
    reconcile_manual(cfg, store, "a")
    for path in (root, middle / "child"):
        cfg.projects["demo"].workspace = str(path)
        with pytest.raises(StageBlocked, match="overlapping"):
            manual.reconcile(cfg, store, "demo", "b")
    cfg.projects["demo"].workspace = str(middle)
    reconcile_manual(cfg, store, "b")
    middle.rename(tmp_path / "moved")
    middle.mkdir()
    for name in ("a", "b"):
        with pytest.raises(StageBlocked):
            run(runner, name)
    seed_legacy(store, "c")
    separate = root / "separate"
    separate.mkdir()
    for path in (middle, separate):
        cfg.projects["demo"].workspace = str(path)
        with pytest.raises(StageBlocked, match="displaced"):
            manual.reconcile(cfg, store, "demo", "c")
    assert not store.manual("c")


@pytest.mark.parametrize("ordinary_first", [True, False])
def test_ordinary_receipt_stays_exclusive(job, ordinary_first):
    cfg, store, runner, root, calls = job
    if ordinary_first:
        fail(runner)
        reconcile_manual(cfg, store)
        seed_legacy(store, "old")
        with pytest.raises(StageBlocked, match="overlapping"):
            manual.reconcile(cfg, store, "demo", "old")
        assert not store.manual("old") and store.manual("j")["receipt"]
        return
    # An ordinary job with saved history is still not a legacy bind.
    def preflight(*args):
        raise StageBlocked("login", "ACPAuthRequired")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("oh_factory.coordinator.check_profile", preflight)
        assert run(runner).error_code == "ACPAuthRequired"
    assert store.manual("j") and not store.manual("j")["receipt"]
    seed_legacy(store, "old")
    reconcile_manual(cfg, store, "old")
    with pytest.raises(StageBlocked, match="overlapping"):
        run(runner)
    assert not calls


def test_workspace_boundaries(job, tmp_path):
    cfg, store, runner, root, calls = job
    cfg.projects["demo"].workspace = str(tmp_path)
    with pytest.raises(ConfigError, match="outside"):
        run(runner)
    cfg.projects["demo"].workspace = str(root)
    cfg.projects["scm"] = cfg.projects["demo"].model_copy(update={"scm": "github"})
    with pytest.raises(ConfigError, match="managed"):
        run(runner)
    del cfg.projects["scm"]
    store.save_delivery("other", {"workspace": str(root / "retained")})
    with pytest.raises(ConfigError, match="managed"):
        run(runner)
    assert not store.job("j") and not calls


def test_fingerprint(job, tmp_path, monkeypatch):
    cfg, store, runner, root, _ = job
    binding = manual.identity(root)
    def inspect():
        return manual.fingerprint(binding)
    (root / ".git").mkdir()
    (root / ".gitignore").write_text("ignored")
    outside = tmp_path / "outside"
    outside.touch()
    (root / "link").symlink_to(outside)
    first = inspect()
    outside.write_text("external")
    assert first == inspect()
    for path in (root / ".git" / "index", root / "ignored", root / "untracked"):
        before = inspect()
        path.write_text("x")
        assert inspect() != before
    (root / "empty").mkdir()
    before = inspect()
    (root / "empty").chmod(0o700)
    (root / "empty").chmod(0o711)
    assert before != inspect()
    for key in ("MAX_ENTRIES", "MAX_BYTES"):
        with monkeypatch.context() as patch, pytest.raises(ConfigError):
            patch.setattr(manual, key, 1)
            inspect()
    (root / ".git").rename(root / "old")
    (root / ".git").write_text("gitdir: ../external")
    with pytest.raises(ConfigError):
        inspect()
    (root / ".git").unlink()
    os.mkfifo(root / "fifo")
    with pytest.raises(ConfigError):
        inspect()


def test_cli_drain_status_and_closure(job, mixed_config, monkeypatch, capsys, tmp_path):
    cfg, store, runner, root, calls = job
    fail(runner)
    closed = []
    close = StateStore.close
    def observe(self):
        close(self)
        closed.append(self)
    monkeypatch.setattr(StateStore, "close", observe)
    monkeypatch.setattr(cli, "load_config", lambda _: cfg)
    args = ["-c", str(mixed_config), "--project", "demo", "--job-id", "j"]
    assert cli.main(["smoke", *args, "--task", "task"]) == 2 and closed
    error = capsys.readouterr().err
    assert "WorkspaceDrainRequired" in error and "reconcile-interrupted" in error and "--plan" in error
    assert cli.main(["reconcile-interrupted", *args, "--plan"]) == 0
    manifest = tmp_path / "plan.json"
    manifest.write_text(json.dumps(attest(json.loads(capsys.readouterr().out))))
    assert cli.main(["reconcile-interrupted", *args, "--manifest", str(manifest), "--retire"]) == 2
    assert cli.main(["reconcile-interrupted", *args, "--manifest", str(manifest)]) == 0
    assert len(closed) == 4


def test_sigkill_with_detached_writer_survives_lease_expiry(job, mixed_config, tmp_path):
    cfg, store, runner, root, calls = job
    canary = root / "canary"
    stop = tmp_path / "stop"
    writer = """
import pathlib, sys, time
canary, stop = map(pathlib.Path, sys.argv[1:])
end = time.monotonic() + 25
with canary.open("ab", buffering=0) as stream:
    while not stop.exists() and time.monotonic() < end:
        stream.write(b"x")
        time.sleep(.02)
"""
    parent = """
import subprocess, sys, time
from types import SimpleNamespace
from oh_factory.config import load_config
from oh_factory.coordinator import Coordinator
from oh_factory.state import StateStore
cfg = load_config(sys.argv[1])
cfg.projects["demo"].stages = cfg.projects["demo"].stages[:1]
def execute(prompt, workspace, model, callback, persistence):
    callback("detached")
    subprocess.Popen([sys.executable, "-c", *sys.argv[2:]], start_new_session=True)
    time.sleep(30)
Coordinator(cfg, StateStore(cfg.state_db), lambda *a: SimpleNamespace(run_stage=execute),
            skip_preflight=True).run_job("demo", "crash", "task")
"""
    process = subprocess.Popen([sys.executable, "-c", parent, str(mixed_config), writer, str(canary), str(stop)])
    try:
        end = time.monotonic() + 15
        while not canary.exists() and process.poll() is None and time.monotonic() < end:
            time.sleep(.02)
        assert canary.exists()
        process.kill()
        assert process.wait(timeout=5) == -signal.SIGKILL
        before = canary.stat().st_size
        with store.db:
            store.db.execute("UPDATE leases SET expires=0 WHERE job_id='crash'")
        reopened = StateStore(cfg.state_db)
        try:
            runner.store = reopened
            for target in ("crash", "new"):
                with pytest.raises(StageBlocked) as error:
                    run(runner, target)
                assert error.value.code == "WorkspaceDrainRequired"
            assert not calls
            end = time.monotonic() + 2
            while canary.stat().st_size <= before and time.monotonic() < end:
                time.sleep(.02)
            assert canary.stat().st_size > before
        finally:
            reopened.close()
    finally:
        stop.touch()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_changed_file_and_mount_refused(job, monkeypatch):
    _, _, _, root, _ = job
    file = root / "tracked"
    file.write_text("original")
    binding = manual.identity(root)
    read = os.read
    def change(*args):
        chunk = read(*args)
        file.write_text("changed")
        return chunk
    with monkeypatch.context() as patch, pytest.raises(ConfigError):
        patch.setattr(os, "read", change)
        manual.fingerprint(binding)
    original = os.stat
    def mounted(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == "tracked":
            return SimpleNamespace(st_dev=result.st_dev + 1)
        return result
    with monkeypatch.context() as patch, pytest.raises(ConfigError):
        patch.setattr(os, "stat", mounted)
        manual.fingerprint(binding)


def test_api_preflight_only_fallback(job, monkeypatch):
    cfg, store, runner, root, calls = job
    cfg.projects["demo"].roles["implement"].profile = "internal"
    cfg.profiles["backup"] = cfg.profiles["internal"].model_copy(update={"model": "other"})
    cfg.profiles["internal"].fallback = ["backup"]
    def check(name, *args):
        if name == "internal":
            raise StageBlocked("missing key", "ApiKeyMissing")
    with monkeypatch.context() as patch:
        patch.setattr("oh_factory.coordinator.check_profile", check)
        assert run(runner, "preflight").status == "completed"
    assert calls == ["backup"]
    fail(runner)
    assert store.manual("j")["operation"] and store.stages("j")[0].attempts == 1


@pytest.mark.parametrize("change", ["lease", "checkpoint", "ack"])
def test_manifest_application_race(job, monkeypatch, change):
    cfg, store, runner, root, _ = job
    fail(runner)
    plan = attest(manual.reconcile(cfg, store, "demo", "j"))
    apply = store.reconcile_manual
    def race(*args):
        if change == "ack":
            apply(*args)
            raise OSError("lost apply acknowledgement")
        with store.db:
            if change == "lease":
                store.db.execute("UPDATE leases SET owner='replacement'")
            else:
                store.db.execute("UPDATE stages SET attempts=2")
        return apply(*args)
    with monkeypatch.context() as patch:
        patch.setattr(store, "reconcile_manual", race)
        with pytest.raises({"lease": StageBlocked, "checkpoint": ConfigError, "ack": OSError}[change]):
            manual.reconcile(cfg, store, "demo", "j", plan)
    record = store.manual("j")
    if change == "ack":
        assert record["receipt"] and record["history"][0]["manifest"] == plan
        with pytest.raises(ConfigError):
            manual.reconcile(cfg, store, "demo", "j", plan)
        assert store.manual("j") == record
    else:
        assert record["operation"] and not record["history"]


def test_metadata_failure_retains_result_and_blocks_dispatch(job, monkeypatch):
    cfg, store, runner, root, calls = job
    def fail_metadata(*args, **kwargs):
        raise OSError("metadata failed")
    monkeypatch.setattr(store, "stage_metadata", fail_metadata)
    row = run(runner)
    assert row.error_code == "OSError" and "metadata failed" in row.error
    result = json.loads(store.attempt_log("j", "implement")[0]["detail"])["result"]
    assert result["output"] == "codex-output" and result["metadata"]["model"] == "fake-default"
    with pytest.raises(StageBlocked):
        run(runner)
    assert calls == ["codex"]


def test_ancestor_and_managed_scan_refused(job):
    cfg, store, runner, root, calls = job
    child = root / "nested"
    child.mkdir()
    cfg.projects["demo"].workspace = str(child)
    fail(runner)
    cfg.projects["demo"].workspace = str(root)
    with pytest.raises(StageBlocked, match="overlapping"):
        run(runner, "other")
    separate = root / "independent"
    separate.mkdir()
    cfg.projects["demo"].workspace = str(separate)
    runner.executor_factory = Scripted(calls, {}).factory
    assert run(runner, "other").status == "completed"
    with store.db:
        store.db.execute("INSERT INTO autofix_scans VALUES ('old',?)",
                         (json.dumps({"source": str(separate / "source")}),))
    with pytest.raises(ConfigError, match="managed"):
        run(runner, "scan")
    assert not store.job("scan")


def test_config_and_manifest_cannot_be_retained_inputs(job, mixed_config):
    cfg, store, runner, root, calls = job
    embedded = root / "config.toml"
    embedded.write_text(mixed_config.read_text())
    with pytest.raises(ConfigError, match="outside"):
        run(Coordinator(load_config(embedded), store))
    fail(runner)
    plan = attest(manual.reconcile(cfg, store, "demo", "j"))
    with pytest.raises(ConfigError, match="outside"):
        manual.reconcile(cfg, store, "demo", "j", plan, manifest_path=root / "manifest")
    assert store.manual("j")["operation"]


def test_dashboard_sees_original_manual_owner_and_history(job, monkeypatch):
    from oh_factory.dashboard import Dashboard
    cfg, store, runner, root, calls = job
    dashboard = Dashboard(cfg, cfg.state_db)
    monkeypatch.setattr("oh_factory.dashboard.os.environ", {})
    observed = []
    def execute(*args):
        observed.append(dashboard.snapshot("j")[0]["status"])
        return StageResult("fixture", "saved", {}, {"model": "first"})
    runner.executor_factory = lambda *a: SimpleNamespace(run_stage=execute)
    assert run(runner).status == "completed" and observed == ["running"]
    result = dashboard.snapshot("j")[0]
    assert result["source"]["kind"] == "brief"
    with store.db:
        store.db.execute("UPDATE runs SET source_kind='brief' WHERE job_id='j'")
    assert run(runner).status == "completed" and observed == ["running"]
    resumed = dashboard.snapshot("j")[0]
    assert resumed["source"]["kind"] == "unknown"
    assert resumed["stages"][0]["attempt_history"] == result["stages"][0]["attempt_history"]
