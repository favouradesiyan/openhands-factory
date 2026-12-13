"""Lease, retry and provider-data boundaries with file-backed state."""
import json
import time
from types import SimpleNamespace

import pytest
from acp.exceptions import RequestError

from oh_factory import cli
from oh_factory.coordinator import Coordinator
from oh_factory.dashboard import Dashboard
from oh_factory.errors import StageBlocked
from oh_factory.executors import StageResult
from oh_factory.fallback import ProviderFailure, acp_failure
from oh_factory.state import StateStore
from test_fallback import config


def scripted(cfg, store, built, failures):
    def factory(name, *_):
        built.append(name)

        def run(prompt, workspace, model, on_conversation, persistence_dir):
            cid = str(len(built))
            on_conversation(cid)
            if failures and name == "primary":
                raise failures.pop(0)
            return StageResult(cid, "ok", {}, {"model": model})
        return SimpleNamespace(run_stage=run)
    return Coordinator(cfg, store, factory, skip_preflight=True)


@pytest.mark.parametrize("reset", [None, -1, True, float("nan"), float("inf"), 10**500, "later", 99, 200])
def test_restart_expiry_and_overlap(tmp_path, monkeypatch, capsys, reset):
    cfg = config(tmp_path)
    clock = [100.]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = StateStore(cfg.state_db)
    built = []
    failure = ProviderFailure("PRIVATE", "UsageLimit", reset_at=reset)
    row, = scripted(cfg, store, built, [failure]).run_job("demo", "j", "task")
    assert row.fallback_reason == "UsageLimit: primary: provider usage limit reached"
    expiry = 200 if reset == 200 else 1000
    store.trip_circuit("j", "implement", "primary", "UsageLimit", 150)
    assert store.circuit("primary")["unavailable_until"] == expiry
    store.close()
    store = StateStore(cfg.state_db)
    built.clear()
    other = scripted(cfg, store, built, [])
    row, = other.run_job("demo", "other", "task")
    assert built == ["fallback"] and row.profile == "fallback"
    assert "unavailable until" in row.fallback_reason and row.fallback_reason.endswith("(UsageLimit)")
    monkeypatch.setattr(cli, "load_config", lambda _: cfg)
    cli._cmd_status(SimpleNamespace(config=None, state_db=None, job_id="j"))
    text = capsys.readouterr().out
    assert "circuit: primary: UsageLimit" in text and "circuit primary unavailable_until=" in text
    assert "PRIVATE" not in text
    clock[0] = expiry + 1
    assert other.run_job("demo", "after", "task")[0].profile == "primary"


def test_retry_restart_preserves_wait_and_primary(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    clock = [100.]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    built = []
    store = StateStore(cfg.state_db)
    first = scripted(cfg, store, built, [ProviderFailure("PRIVATE", "ProviderUnavailable",
                                                       transient=True, retry_after=9)])
    def interrupt(delay, lease):
        assert delay == 9
        raise KeyboardInterrupt
    first._wait = interrupt
    with pytest.raises(KeyboardInterrupt):
        first.run_job("demo", "j", "task")
    assert not store.circuits() and "PRIVATE" not in "\n".join(store.db.iterdump())
    store.close()
    clock[0] += 3
    again = scripted(cfg, StateStore(cfg.state_db), built, [])
    waits = []
    again._wait = lambda delay, lease: waits.append(delay)
    assert again.run_job("demo", "j", "task")[0].profile == "primary"
    assert waits == [6] and built == ["primary", "primary"]


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("outcome", ["retry", "fallback"])
def test_initial_retry_checkpoint_is_owned_and_atomic(tmp_path, monkeypatch, lost, outcome):
    from test_lease_ownership import snapshot
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    store.seed_job("j", "demo", "task", [dict(stage="implement", role="implement", profile="primary")])
    store.save_delivery("j", {"initial_repair": {"dispatch": {"stage": "implement", "after_attempt": 0}}})
    assert store.claim("j", "owner", 60)
    lease = SimpleNamespace(job_id="j", owner="owner", check=lambda: None)
    error = ProviderFailure("PRIVATE", "ProviderUnavailable" if outcome == "retry" else "UsageLimit",
                            transient=outcome == "retry")
    error.stage_metadata = {"contributed": False}
    built = []
    runner = scripted(cfg, store, built, [error])
    method = "log_attempt" if outcome == "retry" else "fallback"
    original = getattr(store, method)

    def race(*args, **kwargs):
        before = snapshot(store)
        if lost:
            with store.db:
                store.db.execute("UPDATE leases SET owner='replacement'")
        try:
            return original(*args, **kwargs)
        finally:
            assert snapshot(store) == before

    event = store._stage_event
    def fail(job, stage, kind):
        if kind == outcome:
            assert store.delivery(job)["initial_repair"]["clean_retry"]["attempt"] == 1
            raise OSError("write failure")
        event(job, stage, kind)

    monkeypatch.setattr(store, method, race)
    monkeypatch.setattr(store, "_stage_event", fail)
    with pytest.raises(StageBlocked if lost else OSError) as caught:
        runner.execute_stage("demo", "j", "implement", "task", tmp_path, lease=lease)
    if lost:
        assert caught.value.code == "LeaseLost"
    assert built == ["primary"] and "clean_retry" not in store.delivery("j")["initial_repair"]
    assert not any(a["outcome"] == outcome for a in store.attempt_log("j", "implement"))
    assert not store.circuits()
    assert store.stages("j")[0].fallback_reason is None


@pytest.mark.parametrize("unknown", [True, False])
def test_terminal_safe_failure(tmp_path, unknown):
    cfg = config(tmp_path)
    cfg.profiles["primary"].fallback = []
    store = StateStore(cfg.state_db)
    failure = acp_failure(RequestError(-32603, "PRIVATE", {
        "codexErrorInfo": "PRIVATE", "errorKind": "overloaded_error"}), "primary")
    assert str(failure) == "primary: provider unavailable"
    if unknown:
        failure = ProviderFailure("PRIVATE", "PRIVATE", transient=True)
    built = []
    runner = scripted(cfg, store, built, [failure] * 3)
    runner._wait = lambda *_: None
    row, = runner.run_job("demo", "j", "task")
    assert row.status == "blocked" and len(built) == (1 if unknown else 3)
    assert bool(store.circuits()) != unknown
    if not unknown:
        assert row.fallback_reason == "ProviderUnavailable: primary: provider unavailable"
        assert [json.loads(r["detail"])["backoff"] for r in store.attempt_log("j", "implement")
                if r["outcome"] == "retry"] == [1, 2]
    assert "PRIVATE" not in "\n".join(store.db.iterdump())
    assert "PRIVATE" not in repr(Dashboard(cfg, cfg.state_db).snapshot())


@pytest.mark.parametrize("drain", [False, True])
@pytest.mark.parametrize("lost", [False, True])
def test_scan_lease_race_or_transaction_rollback(tmp_path, monkeypatch, drain, lost):
    job = "autofix:demo:" + "a" * 32 + ":hunter"
    key = "autofix:demo:scan"
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    store.seed_job(job, "demo", "task", [dict(stage="implement", role="implement", profile="primary")])
    if drain:
        store.save_delivery(job, {"initial_repair": {"receipts": [], "dispatch": {"stage": "implement"}}})
    assert store.claim(key, "owner", 60)
    lease = SimpleNamespace(job_id=key, owner="owner", check=lambda: None)
    built = []
    runner = scripted(cfg, store, built, [ProviderFailure("PRIVATE", "UsageLimit")])
    method = "trip_circuit" if drain else "fallback"
    original = getattr(store, method)
    def snapshot():
        return [list(map(tuple, store.db.execute("SELECT * FROM " + table)))
                for table in ("attempts", "stage_events", "stages", "profile_circuits")]
    def race(*args, **kwargs):
        assert kwargs["lease"] == (key, "owner")
        if lost:
            with store.db:
                store.db.execute("UPDATE leases SET owner='replacement'")
        before = snapshot()
        try:
            original(*args, **kwargs)
        finally:
            assert snapshot() == before
    monkeypatch.setattr(store, method, race)
    if not lost:
        log = store._log_attempt
        def fail(job, stage, outcome, detail):
            if outcome in ("fallback", "circuit"):
                assert store.circuit("primary")
                raise OSError("write failure")
            log(job, stage, outcome, detail)
        monkeypatch.setattr(store, "_log_attempt", fail)
    with pytest.raises(StageBlocked if lost or drain else OSError) as error:
        runner.execute_stage("demo", job, "implement", "task", tmp_path, lease=lease)
    if lost:
        assert error.value.code == "LeaseLost" and store.stages(job)[0].status == "running"
    elif drain:
        assert error.value.code == "WorkspaceDrainRequired" and isinstance(error.value.__cause__, OSError)
    assert not store.circuits() and built == ["primary"]
