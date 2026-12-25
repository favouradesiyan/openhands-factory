"""Independent controls for the connected paths found in the preliminary review."""
import copy
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import replace

import pytest

from oh_factory.autofix import AutofixFactory
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.scm import GitTimeout
from test_autofix import autofix, discover_one, ready
from test_baseline_drain import prepare_reset
from test_delivery import delivery, enable, submit
from test_feedback import finding, publish
from test_gate_drain import JOB
from test_root_feedback_fences import attempt, put, writes
from test_watchdog_status import handoff


def test_baseline_opening_preserves_replacement_dispatch(delivery, monkeypatch):
    env = delivery
    prepare_reset(env, 'enrolled')
    original, changed = Delivery._marked_git, []
    @contextmanager
    def marked(self, data, lease, operation, **kwargs):
        dispatch = data.get('initial_repair', {}).get('dispatch', {})
        if operation == 'stage-baseline' and dispatch.get('stage') == 'implementer' and not changed:
            newer = self.store.delivery(JOB)
            newer['initial_repair']['dispatch'] = {'stage': 'implementer', 'after_attempt': 97}
            put(self.store, newer)
            changed.append(copy.deepcopy(newer))
        with original(self, data, lease, operation, **kwargs):
            yield
    monkeypatch.setattr(Delivery, '_marked_git', marked)
    attempt(env)
    assert changed
    assert env[1].delivery(JOB) == changed[0]
    assert env[3].calls.count('implementer') == 0


@pytest.mark.parametrize('point', ['timeout', 'clear'])
def test_post_author_refusal_keeps_newer_state(delivery, monkeypatch, point):
    env = delivery
    original_git, save, record = Delivery._git, env[1].save_delivery, Delivery._record_failure
    failed, changed = [], []
    def git(self, workspace, *args, **kwargs):
        saved = self.store.delivery(JOB)
        if point == 'timeout' and saved.get('git_timeout', {}).get('operation') == 'post-author' and not failed:
            failed.append(True)
            saved['repair_limit'] = 0
            put(self.store, saved)
            changed.append(copy.deepcopy(saved))
            raise GitTimeout(workspace, args[0], 1)
        return original_git(self, workspace, *args, **kwargs)
    def saving(job, data, *args, **kwargs):
        saved = env[1].delivery(job)
        if (point == 'clear' and not failed and saved and saved.get('git_timeout', {}).get('operation') == 'post-author'
                and not data.get('git_timeout')):
            failed.append(True)
            raise sqlite3.OperationalError('fixture failed marker clear')
        return save(job, data, *args, **kwargs)
    def recording(self, job, data, lease, exc):
        if point == 'clear' and failed:
            newer = self.store.delivery(job)
            newer['repair_limit'] = 0
            put(self.store, newer)
            changed.append(copy.deepcopy(newer))
        return record(self, job, data, lease, exc)
    monkeypatch.setattr(Delivery, '_git', git)
    monkeypatch.setattr(env[1], 'save_delivery', saving)
    monkeypatch.setattr(Delivery, '_record_failure', recording)
    attempt(env)
    assert failed and changed
    assert env[1].delivery(JOB) == changed[-1]
    assert writes(env)[:3] == (0, 0, 0)


def test_publication_refusal_does_not_restore_old_record(delivery, monkeypatch):
    env = delivery
    enable(env)
    changed = []
    def fail(*args, **kwargs):
        newer = env[1].delivery(JOB)
        newer['repair_limit'] = 0
        put(env[1], newer)
        changed.append(copy.deepcopy(newer))
        raise StageBlocked('fixture publication failed', 'SCMFailed')
    monkeypatch.setattr(env[2], 'publish', fail)
    attempt(env)
    assert changed and env[1].delivery(JOB) == changed[0]


def test_watchdog_wrong_sha_preserves_new_limit(handoff, monkeypatch):
    env = handoff
    publish(env)
    original, calls, changed = env[2].feedback, [], []
    def feedback(*args):
        snapshot = original(*args)
        calls.append(True)
        if len(calls) == 2:
            newer = env[1].delivery(JOB)
            newer['repair_limit'] = 0
            put(env[1], newer)
            changed.append(copy.deepcopy(newer))
            return replace(snapshot, sha='f' * 40)
        return snapshot
    monkeypatch.setattr(env[2], 'feedback', feedback)
    attempt(env)
    assert changed and env[1].delivery(JOB) == changed[0]


@pytest.mark.parametrize("outcome", ["passed", "interrupted", "failed"])
def test_repaired_replay_preserves_new_limit(autofix, monkeypatch, outcome):
    factory, _, scm, _, _ = autofix
    _, number = ready(autofix, discover_one(autofix))
    result = factory.c.submit('demo', number)
    assert result['status'] == 'published', result
    job = result['job_id']
    saved = factory.store.delivery(job)
    saved['checks'].pop('autofix_replay')
    saved['repair_limit'] = 3
    factory.store.save_delivery(job, saved)
    original, changed = AutofixFactory.reproduce_repaired, []
    def replay(self, *args, **kwargs):
        newer = factory.store.delivery(job)
        newer['repair_limit'] = 0
        with factory.store.db:
            factory.store.db.execute('UPDATE deliveries SET data=? WHERE job_id=?', (json.dumps(newer), job))
        changed.append(copy.deepcopy(newer))
        if outcome == "interrupted":
            raise StageBlocked("fixture replay interrupted", "ProbeTimeout")
        result = original(self, *args, **kwargs)
        if outcome == "failed":
            args[-1]["status"] = "failed"
        return result
    monkeypatch.setattr(AutofixFactory, 'reproduce_repaired', replay)
    before = scm.pushes, scm.updates
    try:
        factory.c.submit('demo', number)
    except StateReconciliationError:
        pass
    assert changed and factory.store.delivery(job) == changed[0]
    assert (scm.pushes, scm.updates) == before


def test_failed_obsolete_receipt_save_does_not_retire_verifier(delivery, monkeypatch):
    env = delivery
    publish(env)
    f = finding(env)
    env[2].findings = [f]
    execute = env[-1].execute_stage
    def stop(*args, **kwargs):
        if ':feedback:' in args[1]:
            raise KeyboardInterrupt
        return execute(*args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(env[-1], 'execute_stage', stop)
        with pytest.raises(KeyboardInterrupt):
            submit(env)
    child = f'{JOB}:feedback:{f.key}'
    before = env[1].stages(child)
    assert before and before[0].status == 'pending'
    env[2].findings = []
    with env[1].db:
        env[1].db.execute("""CREATE TRIGGER refuse_obsolete BEFORE UPDATE ON deliveries
            WHEN NEW.job_id='demo:issue-3' AND json_extract(NEW.data,'$.feedback_pending') IS NULL
            BEGIN SELECT RAISE(ABORT, 'fixture parent save refused'); END""")
    attempt(env)
    assert env[1].delivery(JOB)['feedback_pending'] == f.key
    assert env[1].stages(child) == before


def test_legacy_feedback_refusal_preserves_new_limit(autofix, monkeypatch):
    from test_autofix_recovery import legacy_proof
    factory, _, scm, _, _ = autofix
    found, number = ready(autofix, discover_one(autofix))
    result = factory.c.submit("demo", number)
    assert result["status"] == "published", result
    legacy_proof(factory, found["fingerprint"])
    job = result["job_id"]
    original, changed = scm.feedback, []
    def feedback(*args):
        snapshot = original(*args)
        newer = factory.store.delivery(job)
        newer["repair_limit"] = 0
        with factory.store.db:
            factory.store.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(newer), job))
        changed.append(copy.deepcopy(newer))
        return replace(snapshot, sha="f" * 40)
    monkeypatch.setattr(scm, "feedback", feedback)
    try:
        factory.c.submit("demo", number)
    except StateReconciliationError:
        pass
    assert changed and factory.store.delivery(job) == changed[-1]


@pytest.mark.parametrize("committed", [False, True])
def test_unknown_legacy_feedback_save_preserves_newer_record(autofix, monkeypatch, committed):
    from test_autofix_recovery import legacy_proof
    factory, _, scm, _, _ = autofix
    found, number = ready(autofix, discover_one(autofix))
    result = factory.c.submit("demo", number)
    assert result["status"] == "published", result
    legacy_proof(factory, found["fingerprint"])
    job = result["job_id"]
    saved = factory.store.delivery(job)
    saved["repair_limit"] = 2
    factory.store.save_delivery(job, saved)
    factory.p.feedback.review_bots = {"qodo[bot]": 42}
    receipt = finding((None, None, scm))
    scm.findings = [receipt]
    save, changed = factory.store.save_delivery, []

    def saving(job_id, data, **kwargs):
        if data.get("error_code") == "VerificationRequired" and kwargs.get("expected") and not changed:
            if committed:
                save(job_id, data, **kwargs)
            newer = factory.store.delivery(job)
            newer["repair_limit"] = 0
            with factory.store.db:
                factory.store.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(newer), job))
            changed.append(copy.deepcopy(newer))
            raise sqlite3.OperationalError("fixture unconfirmed legacy feedback save")
        return save(job_id, data, **kwargs)

    monkeypatch.setattr(factory.store, "save_delivery", saving)
    before = scm.pushes, scm.updates
    with pytest.raises(StateReconciliationError, match="cannot confirm feedback receipt save"):
        factory.c.submit("demo", number)
    assert len(changed) == 1
    assert factory.store.delivery(job) == changed[0]
    if committed:
        assert changed[0]["feedback_pending"] == receipt.key
        assert changed[0]["feedback_receipts"][receipt.key]["status"] == "verifying"
    else:
        assert receipt.key not in changed[0].get("feedback_receipts", {})
    assert (scm.pushes, scm.updates) == before
