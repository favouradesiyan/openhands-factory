"""Retry checkpoints, timeouts and read failures around the marked stage check. Injected faults only."""
import sqlite3

import pytest

from conftest import reconcile_delivery
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StateReconciliationError
from test_baseline_drain import fail_once
from test_delivery import delivery, submit  # noqa: F401
from test_feedback import restart
from test_git_drain import DRAIN, expire  # noqa: F401
from oh_factory.delivery import Delivery
from test_source_check import ROLES, at_check, core, durable, enrol, interrupt
from test_writer_handoff import replaceable


@pytest.mark.parametrize("stage", ["planner", "implementer"])
@pytest.mark.parametrize("cut", ["crash", "timeout"])
def test_open_retry_checkpoint_survives(delivery, monkeypatch, expire, cut, stage):
    """The check changes nothing but the marker, compared with the state saved just before it opens."""
    env = enrol(delivery)
    replaceable(env, stage)
    fail_once(env)
    if stage == "planner":
        env[3].hooks.pop("implementer")
        from test_writer_handoff import no_contribution

        def planner(workspace):
            if env[3].calls.count("planner") == 1:
                raise no_contribution("transient")
        env[3].hooks["planner"] = planner
    with monkeypatch.context() as m:
        m.setattr(Coordinator, "_wait", lambda *a, **k: interrupt(None, None))
        with pytest.raises(KeyboardInterrupt):
            submit(env)
    before = durable(env)
    policy = before[0]["initial_repair"]
    assert policy["dispatch"] == {"stage": stage, "after_attempt": 0}
    assert policy["clean_retry"] == {"proof_version": 1, "stage": stage, "attempt": 1}
    # Existing behaviour: rerunning a completed earlier reviewer or planner saves the dispatch as settled.
    at_open, original = [], Delivery._source_check

    def opening(self, data, lease):
        at_open.append(durable(env))
        return original(self, data, lease)
    monkeypatch.setattr(Delivery, "_source_check", opening)
    env = restart(env)
    if cut == "crash":
        at_check(monkeypatch, 0, interrupt)
        with pytest.raises(KeyboardInterrupt):
            submit(env)
    else:
        at_check(monkeypatch, 0, lambda self, data: expire("status"))
        assert submit(env)["error_code"] == "GitTimeout"
    saved = durable(env)
    marker = saved[0]["git_timeout"]
    assert marker["operation"] == ("source-check" if cut == "crash" else "status")
    assert bool(marker.get("pending")) == (cut == "crash") and "superseded" not in marker
    entry = at_open[0]
    assert core(saved[0]) == core(entry[0]) and saved[1:] == entry[1:]
    lost = {k for k in policy if entry[0]["initial_repair"].get(k) != policy[k]}
    assert lost == ({"dispatch"} if stage == "implementer" else set())
    env = restart(env)
    calls = list(env[3].calls)
    assert submit(env)["error_code"] == DRAIN and env[3].calls == calls
    reconcile_delivery(env)
    assert core(durable(env)[0])["initial_repair"] == core(entry[0])["initial_repair"]
    result = submit(env)
    assert result["status"] == "dry-run", result
    assert env[3].calls == calls + ROLES[ROLES.index(stage):]
    assert result["initial_repair"]["receipts"] == policy["receipts"] == []


def test_unreadable_saved_delivery_writes_nothing(delivery, monkeypatch):
    env, armed = enrol(delivery), []
    read = env[1].delivery
    original = Delivery._source_check

    def failing(job):
        if armed:
            raise sqlite3.OperationalError("disk I/O error")
        return read(job)

    def check(self, data, lease):
        armed.append(durable(env))
        return original(self, data, lease)
    monkeypatch.setattr(env[1], "delivery", failing)
    monkeypatch.setattr(Delivery, "_source_check", check)
    with pytest.raises(StateReconciliationError):
        submit(env)
    assert durable(env) == armed[0] and env[3].calls == []
