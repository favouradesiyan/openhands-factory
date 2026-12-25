"""Delivery and feature outcomes across dispatch, persistence and cleanup failures."""
import signal
import sqlite3
from concurrent.futures import Future
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.lease import Lease
from test_delivery import delivery  # noqa: F401
from test_feature import DeferredFuture, feature, spec  # noqa: F401


@pytest.mark.parametrize("fault", [sqlite3.OperationalError, OSError])
def test_cleanup_does_not_replace_uncertain_failure_diagnostic(fault):
    def release(*args):
        raise fault("release failed")
    store = SimpleNamespace(renew=lambda *a: True, release=release)
    with pytest.raises(StateReconciliationError, match="DirtyWorkspace"):
        with Lease(store, "owned-job", "owned-token", 3600):
            raise StateReconciliationError("DirtyWorkspace: cannot confirm failure recording")


@pytest.mark.parametrize("repeat", [False, True], ids=["visible-error", "no-redispatch"])
def test_feature_preserves_uncertainty_and_stops_retry(feature, monkeypatch, repeat):
    factory = feature[-1]
    factory.import_spec("uncertain-feature", spec({"key": "a", "repo": "owner/repo", "issue": 42}))
    calls = []

    class Pool:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def submit(self, fn, *args):
            calls.append(args[3])
            result = Future()
            result.set_exception(StateReconciliationError("DirtyWorkspace: cannot confirm failure recording"))
            return result

    monkeypatch.setattr("oh_factory.feature.ProcessPoolExecutor", Pool)
    result = factory.tick("uncertain-feature")
    assert calls == [42]
    if repeat:
        factory.tick("uncertain-feature")
        assert calls == [42], "an uncertain child was dispatched a second time"
    else:
        assert result["status"] == "blocked"
        assert result["error_code"] == "StateReconciliationError"
        assert "DirtyWorkspace" in result["error"]


@pytest.mark.parametrize("fail_stop", [False, True, "takeover"])
def test_feature_collects_other_children_and_releases_reservations(feature, monkeypatch, fail_stop):
    import json

    cfg, store, scm, _, _, factory = feature
    cfg.max_active = cfg.projects["demo"].max_active = cfg.projects["demo"].feature.max_active = 3
    scm.add(44)
    factory.import_spec("parallel", spec({"key": "a", "repo": "owner/repo", "issue": 42},
                                         {"key": "b", "repo": "owner/repo", "issue": 43},
                                         {"key": "c", "repo": "owner/repo", "issue": 44}))
    events = []

    class Pool:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            events.append("closed")

        def submit(self, fn, *args):
            number = args[3]
            events.append(number)
            if number == 44:
                raise RuntimeError("later submission failed")

            def result():
                assert store.owns(*args[-1])
                events.append(f"result-{number}")
                if number == 42:
                    raise StateReconciliationError("DirtyWorkspace: cannot confirm failure recording")
                return {"status": "dry-run"}
            return DeferredFuture(result)

    monkeypatch.setattr("oh_factory.feature.ProcessPoolExecutor", Pool)
    if fail_stop:
        save = store.save_feature

        def fail(key, data, **kwargs):
            if data.get("error_code") == "StateReconciliationError":
                if fail_stop == "takeover":
                    with sqlite3.connect(cfg.state_db) as db:
                        db.execute("UPDATE leases SET owner='successor' WHERE job_id='feature:parallel:scheduler'")
                    return save(key, data, **kwargs)
                raise OSError("PRIVATE")
            return save(key, data, **kwargs)
        monkeypatch.setattr(store, "save_feature", fail)
        if fail_stop == "takeover":
            with pytest.raises(StageBlocked) as err:
                factory.tick("parallel")
            assert err.value.code == "LeaseLost"
            assert store.owns("feature:parallel:scheduler", "successor")
            store.release("feature:parallel:scheduler", "successor")
        else:
            with pytest.raises(StateReconciliationError, match="DirtyWorkspace.*Cannot confirm feature stop") as err:
                factory.tick("parallel")
            assert "PRIVATE" not in str(err.value)
    else:
        factory.tick("parallel")
        assert factory.tick("parallel")["status"] == "blocked"
    assert events == [42, 43, 44, "result-42", "result-43", "closed"]
    with sqlite3.connect(cfg.state_db) as db:
        saved = json.loads(db.execute("SELECT data FROM features WHERE feature_id='parallel'").fetchone()[0])
        assert db.execute("SELECT * FROM leases").fetchall() == []
        assert db.execute("SELECT * FROM capacity JOIN leases USING(job_id)").fetchall() == []
    if fail_stop:
        assert saved["status"] == "running"
    else:
        assert saved["error_code"] == "StateReconciliationError"
        assert "DirtyWorkspace" in saved["error"] == saved["tasks"]["a"]["error"]
        assert saved["tasks"]["b"]["status"] == "dry-run"


def stored(outcome):
    future = Future()
    if outcome == "cancelled":
        assert future.cancel()
    elif isinstance(outcome, BaseException):
        future.set_exception(outcome)
    else:
        future.set_result(outcome)
    return future


def dispatch_stored(feature, monkeypatch, outcomes):
    """Dispatch one child per outcome; return the scheduler and the submitted issue numbers."""
    cfg, _, scm, _, _, factory = feature
    cfg.max_active = cfg.projects["demo"].max_active = cfg.projects["demo"].feature.max_active = len(outcomes)
    scm.add(44)
    futures = dict(zip((42, 43, 44), outcomes))
    factory.import_spec("stored", spec(*({"key": key, "repo": "owner/repo", "issue": number}
                                         for key, number in zip("abc", futures))))
    calls = []

    def submit(fn, *args):
        calls.append(args[3])
        return futures[args[3]]
    monkeypatch.setattr("oh_factory.feature.ProcessPoolExecutor",
                        lambda **kw: nullcontext(SimpleNamespace(submit=submit)))
    return factory, calls


@pytest.mark.parametrize("first", [KeyboardInterrupt("PRIVATE"), SystemExit("PRIVATE"), "cancelled"],
                         ids=["interrupt", "exit", "cancelled"])
@pytest.mark.parametrize("uncertain", [True, False], ids=["uncertain-sibling", "alone"])
def test_stored_worker_interruption_does_not_skip_siblings(feature, monkeypatch, first, uncertain):
    name = "CancelledError" if first == "cancelled" else type(first).__name__
    outcomes = [stored(first), stored({"status": "dry-run"})]
    if uncertain:
        outcomes.insert(1, stored(StateReconciliationError("GitFailed: recorder uncertain")))
    factory, calls = dispatch_stored(feature, monkeypatch, outcomes)
    saved = factory.tick("stored")
    assert saved == factory.store.feature("stored") and "PRIVATE" not in str(saved)
    assert saved["tasks"]["a"]["status"] == "blocked" and saved["tasks"]["a"]["error_code"] == name
    assert saved["tasks"]["c" if uncertain else "b"]["status"] == "dry-run"
    assert factory.store.db.execute("SELECT * FROM leases").fetchall() == []
    if uncertain:
        assert saved["status"] == "blocked" and saved["error_code"] == "StateReconciliationError"
        assert "GitFailed" in saved["error"] == saved["tasks"]["b"]["error"]
        assert factory.tick("stored") == saved and calls == [42, 43, 44]
    else:
        assert saved["status"] == "waiting" and calls == [42, 43]


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_stored_worker_interruption_does_not_hide_lost_lease(feature, monkeypatch, interruption):
    factory, _ = dispatch_stored(feature, monkeypatch, [
        stored(interruption()), stored(StageBlocked("worker lease lost", "LeaseLost"))])
    with pytest.raises(StageBlocked) as error:
        factory.tick("stored")
    assert error.value.code == "LeaseLost"


def test_scheduler_interrupt_while_waiting_still_propagates(feature, monkeypatch):
    class Waiting(Future):
        def exception(self, timeout=None):
            signal.raise_signal(signal.SIGINT)  # Python's real handler interrupts this thread.

        result = exception

    waiting = Waiting()
    waiting.set_result({"status": "dry-run"})
    factory, calls = dispatch_stored(feature, monkeypatch, [waiting])
    # A background shell job inherits an ignored SIGINT.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            factory.tick("stored")
    finally:
        signal.signal(signal.SIGINT, previous)
    assert calls == [42] and factory.store.feature("stored")["status"] == "running"
    assert factory.store.db.execute("SELECT * FROM leases").fetchall() == []


@pytest.mark.parametrize("cleanup", ["owns", "release"])
@pytest.mark.parametrize("lost", [False, True])
def test_tick_reservation_cleanup_keeps_cli_diagnostic(delivery, monkeypatch, capsys, cleanup, lost):
    from oh_factory import cli
    from oh_factory.delivery import Delivery
    from test_delivery import submit

    cfg, store, scm, agents, coordinator = delivery
    agents.replies["plan_reviewer"] = "No.\nVERDICT: REJECT"
    assert submit(delivery)["error_code"] == "ReviewRejected"
    data = store.delivery("demo:issue-3")
    data["repairs"] = [{}]
    store.save_delivery("demo:issue-3", data)
    monkeypatch.setattr(Delivery, "can_resume_repair", lambda *args: True)
    attempted = []

    def fail(*args):
        attempted.append(cleanup)
        raise sqlite3.OperationalError("PRIVATE")

    def uncertain(self, number, reservation):
        monkeypatch.setattr(store, cleanup, fail)
        if lost:
            raise StageBlocked("ownership lost", "LeaseLost")
        raise StateReconciliationError("DirtyWorkspace: cannot confirm failure recording")
    monkeypatch.setattr(Delivery, "submit", uncertain)
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    monkeypatch.setattr(cli, "StateStore", lambda path: store)
    monkeypatch.setattr(cli, "Coordinator", lambda cfg, state: coordinator)
    coordinator.scms["demo"] = scm
    assert cli.main(["tick", "-c", "unused", "--project", "demo"]) == 2
    shown = capsys.readouterr().err
    assert attempted == [cleanup] and "PRIVATE" not in shown
    assert ("ownership lost" if lost else "DirtyWorkspace") in shown


@pytest.mark.parametrize("cleanup", ["owns", "release"])
def test_successful_retry_does_not_hide_its_cleanup_failure(delivery, monkeypatch, cleanup):
    from oh_factory.delivery import Delivery
    from test_delivery import submit

    _, store, scm, agents, coordinator = delivery
    agents.replies["plan_reviewer"] = "No.\nVERDICT: REJECT"
    assert submit(delivery)["error_code"] == "ReviewRejected"
    data = store.delivery("demo:issue-3")
    data["repairs"] = [{}]
    store.save_delivery("demo:issue-3", data)
    monkeypatch.setattr(Delivery, "can_resume_repair", lambda *args: True)

    def failed_cleanup(*args):
        raise sqlite3.OperationalError("current cleanup failed")

    def completed(self, number, reservation):
        monkeypatch.setattr(store, cleanup, failed_cleanup)
        return {"job_id": "demo:issue-3", "status": "dry-run"}

    monkeypatch.setattr(Delivery, "submit", completed)
    try:
        raise StateReconciliationError("previous call failed")
    except StateReconciliationError:
        with pytest.raises(sqlite3.OperationalError, match="current cleanup failed"):
            coordinator.tick("demo", scm)


@pytest.mark.parametrize("fault", ["reserve", "rotation", "intake", "submit", "offline"])
def test_partial_dispatch_collects_uncertain_child(feature, monkeypatch, fault):
    from oh_factory.delivery import Delivery

    cfg, store, _, _, _, factory = feature
    cfg.max_active = cfg.projects["demo"].max_active = cfg.projects["demo"].feature.max_active = 2
    factory.import_spec("partial", spec({"key": "a", "repo": "owner/repo", "issue": 42},
                                        {"key": "b", "repo": "owner/repo", "issue": 43}))
    events = []
    save, reserve = store.save_feature, Delivery.reserve

    def rotation(key, data, **kwargs):
        if data.get("last_dispatched") == "b" and (fault == "offline" or
                                                  fault == "rotation" and not data.get("error_code")):
            raise sqlite3.OperationalError("PRIVATE rotation")
        return save(key, data, **kwargs)

    def claim(self, number):
        if number == 43 and fault == "reserve":
            raise OSError("PRIVATE reservation")
        result = reserve(self, number)
        if number == 43 and fault == "intake":
            def refuse(*args):
                raise StageBlocked("changed admission", "IneligibleIssue")
            monkeypatch.setattr(Delivery, "_intake", refuse)
        return result

    def submit(fn, *args):
        if args[3] == 43:
            assert fault == "submit"
            raise RuntimeError("PRIVATE submission")
        events.append(args[3])

        def result():
            assert store.owns(*args[-1])
            events.append("collected")
            raise StateReconciliationError("GitFailed: git status failed (exit -9)")
        return DeferredFuture(result)

    monkeypatch.setattr(store, "save_feature", rotation)
    monkeypatch.setattr(Delivery, "reserve", claim)
    monkeypatch.setattr("oh_factory.feature.ProcessPoolExecutor", lambda **kw: nullcontext(SimpleNamespace(submit=submit)))
    if fault == "offline":
        with pytest.raises(StateReconciliationError, match="GitFailed.*Cannot confirm feature stop") as error:
            factory.tick("partial")
        assert "PRIVATE" not in str(error.value)
        assert store.feature("partial")["status"] == "running"
    else:
        factory.tick("partial")
        saved = store.feature("partial")
        assert saved["status"] == "blocked" and saved["error_code"] == "StateReconciliationError"
        assert "exit -9" in saved["tasks"]["a"]["error"] == saved["error"]
        assert "PRIVATE" not in str(saved)
        assert factory.tick("partial") == saved
    assert events == [42, "collected"]


@pytest.mark.parametrize("cleanup", ["child", "scheduler"])
@pytest.mark.parametrize("outcome", ["success", "lost", "child-lost", "uncertain"])
def test_feature_release_priority(feature, monkeypatch, cleanup, outcome):
    _, store, _, _, _, factory = feature
    factory.import_spec("cleanup", spec({"key": "a", "repo": "owner/repo", "issue": 42}))
    release = store.release
    attempted = []

    def failed_release(job, owner):
        if job.startswith("feature:") == (cleanup == "scheduler"):
            attempted.append(job)
            raise sqlite3.OperationalError("PRIVATE cleanup")
        return release(job, owner)

    def result():
        monkeypatch.setattr(store, "release", failed_release)
        if outcome == "uncertain":
            raise StateReconciliationError("GitFailed: cannot confirm failure recording")
        if outcome == "child-lost":
            raise StageBlocked("worker lease lost", "LeaseLost")
        if outcome == "lost":
            with store.db:
                store.db.execute("UPDATE leases SET owner='successor' WHERE job_id='feature:cleanup:scheduler'")
        return {"status": "dry-run"}

    pool = SimpleNamespace(submit=lambda *args: DeferredFuture(result))
    monkeypatch.setattr("oh_factory.feature.ProcessPoolExecutor", lambda **kw: nullcontext(pool))
    if outcome == "success":
        with pytest.raises(sqlite3.OperationalError, match="PRIVATE cleanup"):
            factory.tick("cleanup")
    elif outcome in ("lost", "child-lost"):
        with pytest.raises(StageBlocked) as error:
            factory.tick("cleanup")
        assert error.value.code == "LeaseLost"
        if outcome == "lost":
            assert store.owns("feature:cleanup:scheduler", "successor")
    else:
        saved = factory.tick("cleanup")
        assert saved["error_code"] == "StateReconciliationError" and "GitFailed" in saved["error"]
        assert factory.tick("cleanup") == saved
    assert len(attempted) == 1


def test_feature_does_not_store_either_persistence_error(feature, monkeypatch):
    from oh_factory.delivery import Delivery

    _, store, _, _, coordinator, factory = feature
    factory.import_spec("private", spec({"key": "a", "repo": "owner/repo", "issue": 42}))

    def fail_phase(*args, **kwargs):
        def fail_save(*args, **kwargs):
            raise OSError("PRIVATE recorder")
        monkeypatch.setattr(store, "save_delivery", fail_save)
        raise sqlite3.OperationalError("PRIVATE original")

    def submit(fn, *args):
        return DeferredFuture(lambda: Delivery(coordinator, args[2]).submit(args[3], args[-1]))

    monkeypatch.setattr(store, "run_phase", fail_phase)
    monkeypatch.setattr("oh_factory.feature.ProcessPoolExecutor", lambda **kw: nullcontext(SimpleNamespace(submit=submit)))
    factory.tick("private")
    saved = store.feature("private")
    assert saved["error_code"] == "StateReconciliationError"
    assert "PRIVATE" not in str(saved)
    assert "OperationalError" in saved["error"] == saved["tasks"]["a"]["error"]
    assert "OSError" in saved["error"]
