"""Independent controls for changes during dispatch, admission and Git inspection."""
import json
import sqlite3
from contextlib import contextmanager

import pytest

from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from test_delivery import delivery, submit
from test_feedback import finding, publish, repair
from test_gate_drain import JOB, writes
from test_watchdog_status import handoff
from test_git_drain import prepare
from test_writer_handoff import replaceable


def test_terminal_failure_preserves_replacement_dispatch(delivery):
    prepare(delivery, "enrolled")
    replaceable(delivery, "implementer", partial_work="preserve")
    saved_at_failure, stages_at_failure = [], []
    def terminal(workspace):
        saved = delivery[1].delivery(JOB)
        saved["initial_repair"]["dispatch"] = {"stage": "implementer", "after_attempt": 97}
        with delivery[1].db:
            delivery[1].db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(saved), JOB))
        saved_at_failure.append(saved["initial_repair"])
        stages_at_failure.append(delivery[1].stages(JOB))
        (workspace / "preserve.txt").write_text("work")
        raise RuntimeError("fixture terminal failure")
    delivery[3].hooks["implementer"] = terminal
    try:
        result = submit(delivery)
    except StateReconciliationError:
        pass
    assert saved_at_failure, json.dumps(locals().get("result"), sort_keys=True)
    assert delivery[1].delivery(JOB)["initial_repair"] == saved_at_failure[0]
    assert delivery[1].stages(JOB) == stages_at_failure[0]
    assert delivery[3].calls.count("implementer") == 1


@pytest.mark.parametrize("proof", ["verifier", "prior-review"])
def test_admission_does_not_charge_changed_completion(handoff, monkeypatch, proof):
    env = handoff
    publish(env)
    env[2].findings = [finding(env)]
    repair(env)
    start, captured = env[1].start_repair, []
    def changed(job, proposed, owner, **kwargs):
        key = proposed["repair"]["receipt"]
        child = f"{job}:feedback:{key}"
        with env[1].db:
            if proof == "verifier":
                env[1].db.execute("UPDATE stages SET status='pending',output=NULL,evidence_id=NULL WHERE job_id=?", (child,))
            else:
                env[1].db.execute("UPDATE stages SET output='Changed approval\nVERDICT: APPROVE' WHERE job_id=? AND stage='diff_reviewer'", (job,))
        captured.append((env[1].delivery(job), env[1].stages(job), writes(env)))
        return start(job, proposed, owner, **kwargs)
    monkeypatch.setattr(env[1], "start_repair", changed)
    try:
        result = submit(env)
    except StateReconciliationError:
        pass
    assert captured
    saved = env[1].delivery(JOB)
    assert not saved.get("repairs") and not saved.get("repair")
    assert saved["feedback_pending"] == captured[0][0]["feedback_pending"]
    assert env[1].stages(JOB) == captured[0][1] and writes(env) == captured[0][2]


def test_gate_clear_preserves_changed_checks(handoff, monkeypatch):
    env, original, changed = handoff, Delivery._clean, []
    def clean(self, workspace):
        saved = self.store.delivery(JOB)
        if saved and saved.get("git_timeout", {}).get("operation") == "delivery-gate" and not changed:
            saved["checks"]["status"] = "failed"
            with self.store.db:
                self.store.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(saved), JOB))
            changed.append(saved)
        return original(self, workspace)
    monkeypatch.setattr(Delivery, "_clean", clean)
    try:
        result = submit(env)
    except StateReconciliationError:
        pass
    assert changed, json.dumps(locals().get("result"), sort_keys=True)
    saved = env[1].delivery(JOB)
    assert saved["checks"] == changed[0]["checks"]
    assert saved["git_timeout"] == changed[0]["git_timeout"]
    assert writes(env)[:3] == (0, 0, 0)


def test_guard_release_lease_loss_is_not_replaced_by_gate_refusal(handoff, monkeypatch):
    env, gate, guards = handoff, Delivery._gate, handoff[1].write_guards
    entered, writes_after_loss = [], []
    save = env[1].save_delivery
    def saving(*args, **kwargs):
        if entered and entered[-1] == "lease-lost":
            writes_after_loss.append(True)
        return save(*args, **kwargs)
    def refuse(self, *args, **kwargs):
        gate(self, *args, **kwargs)
        if entered:
            raise StageBlocked("fixture gate refusal", "PublicationBlocked")
    @contextmanager
    def losing(*args, **kwargs):
        with guards(*args, **kwargs):
            entered.append("guard")
            try:
                yield
            finally:
                entered.append("lease-lost")
                raise StageBlocked("fixture guard ownership lost", "LeaseLost")
    monkeypatch.setattr(env[1], "write_guards", losing)
    monkeypatch.setattr(env[1], "save_delivery", saving)
    monkeypatch.setattr(Delivery, "_gate", refuse)
    with pytest.raises(StageBlocked) as error:
        submit(env)
    assert error.value.code == "LeaseLost"
    assert not writes_after_loss and writes(env)[:3] == (0, 0, 0)


def test_admission_preserves_a_reduced_durable_repair_limit(handoff, monkeypatch):
    env = handoff
    publish(env)
    env[2].findings = [finding(env)]
    repair(env)
    start, captured = env[1].start_repair, []
    def changed(job, proposed, owner, **kwargs):
        saved = env[1].delivery(job)
        saved["repair_limit"] = 0
        with env[1].db:
            env[1].db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(saved), job))
        captured.append((saved, env[1].stages(job), writes(env)))
        return start(job, proposed, owner, **kwargs)
    monkeypatch.setattr(env[1], "start_repair", changed)
    try:
        submit(env)
    except StateReconciliationError:
        pass
    assert captured
    saved = env[1].delivery(JOB)
    assert saved["repair_limit"] == 0
    assert not saved.get("repairs") and not saved.get("repair")
    assert env[1].stages(JOB) == captured[0][1] and writes(env) == captured[0][2]


def test_lost_admission_ack_preserves_changes_before_failure_recording(handoff, monkeypatch):
    env = handoff
    publish(env)
    env[2].findings = [finding(env)]
    repair(env)
    start, record = env[1].start_repair, Delivery._record_failure
    admitted, captured = [], []
    def lost(*args, **kwargs):
        start(*args, **kwargs)
        admitted.append(True)
        raise sqlite3.OperationalError("fixture lost admission acknowledgement")
    def newer(self, job, data, lease, exc):
        if admitted:
            saved = self.store.delivery(job)
            saved["repair_limit"] = 0
            with self.store.db:
                self.store.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(saved), job))
            captured.append((saved, self.store.stages(job), writes(env)))
        return record(self, job, data, lease, exc)
    monkeypatch.setattr(env[1], "start_repair", lost)
    monkeypatch.setattr(Delivery, "_record_failure", newer)
    try:
        submit(env)
    except StateReconciliationError:
        pass
    assert captured
    assert env[1].delivery(JOB) == captured[0][0]
    assert env[1].stages(JOB) == captured[0][1] and writes(env) == captured[0][2]
