"""Independent reproductions of the two reviewed caller-boundary gaps."""
import sqlite3
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from oh_factory.errors import StateReconciliationError
from oh_factory.lease import Lease
from test_delivery import delivery  # noqa: F401
from test_feature import feature, spec  # noqa: F401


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


@pytest.mark.parametrize("fail_stop", [False, True])
def test_feature_collects_other_children_and_releases_reservations(feature, monkeypatch, fail_stop):
    import json

    cfg, store, _, _, _, factory = feature
    cfg.max_active = cfg.projects["demo"].max_active = cfg.projects["demo"].feature.max_active = 2
    factory.import_spec("parallel", spec({"key": "a", "repo": "owner/repo", "issue": 42},
                                         {"key": "b", "repo": "owner/repo", "issue": 43}))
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

            def result():
                events.append(f"result-{number}")
                if number == 42:
                    raise StateReconciliationError("DirtyWorkspace: cannot confirm failure recording")
                return {"status": "dry-run"}
            return SimpleNamespace(result=result)

    monkeypatch.setattr("oh_factory.feature.ProcessPoolExecutor", Pool)
    if fail_stop:
        save = store.save_feature

        def fail(key, data, **kwargs):
            if data.get("error_code") == "StateReconciliationError":
                raise OSError("PRIVATE")
            return save(key, data, **kwargs)
        monkeypatch.setattr(store, "save_feature", fail)
        with pytest.raises(StateReconciliationError, match="DirtyWorkspace.*Cannot confirm feature stop") as err:
            factory.tick("parallel")
        assert "PRIVATE" not in str(err.value)
    else:
        factory.tick("parallel")
        assert factory.tick("parallel")["status"] == "blocked"
    assert events == [42, 43, "result-42", "result-43", "closed"]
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


@pytest.mark.parametrize("cleanup", ["owns", "release"])
def test_tick_reservation_cleanup_keeps_cli_diagnostic(delivery, monkeypatch, capsys, cleanup):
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
        raise StateReconciliationError("DirtyWorkspace: cannot confirm failure recording")
    monkeypatch.setattr(Delivery, "submit", uncertain)
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    monkeypatch.setattr(cli, "StateStore", lambda path: store)
    monkeypatch.setattr(cli, "Coordinator", lambda cfg, state: coordinator)
    coordinator.scms["demo"] = scm
    assert cli.main(["tick", "-c", "unused", "--project", "demo"]) == 2
    shown = capsys.readouterr().err
    assert attempted == [cleanup] and "DirtyWorkspace" in shown and "PRIVATE" not in shown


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
