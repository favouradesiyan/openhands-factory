"""Independent race controls for publication and feedback state admission."""
import copy
import json
import sqlite3
from dataclasses import replace

import pytest

from oh_factory.delivery import Delivery
from oh_factory.errors import StateReconciliationError
from test_delivery import delivery, enable, submit
from test_feedback import finding, publish, repair
from test_gate_drain import JOB
from test_watchdog_status import handoff
from test_writer_handoff import replaceable


def writes(env):
    scm = env[2]
    return scm.pushes, scm.creates, scm.updates, list(getattr(scm, "status_calls", []))


def put(store, data):
    with store.db:
        store.db.execute('UPDATE deliveries SET data=? WHERE job_id=?', (json.dumps(data), JOB))


def attempt(env):
    try:
        return submit(env)
    except StateReconciliationError:
        return env[1].delivery(JOB)


def test_changed_checks_during_review_cannot_publish(delivery):
    env = delivery
    enable(env)
    env[0].projects['demo'].initial_max_repairs = 5
    changed = []
    def alter(workspace):
        saved = env[1].delivery(JOB)
        saved['checks']['status'] = 'failed'
        put(env[1], saved)
        changed.append(copy.deepcopy(saved['checks']))
    env[3].hooks['diff_reviewer'] = alter
    attempt(env)
    assert changed
    assert env[1].delivery(JOB)['checks'] == changed[0]
    assert writes(env)[:3] == (0, 0, 0)


def test_successful_author_preserves_replacement_dispatch(delivery):
    env = delivery
    env[0].projects['demo'].initial_max_repairs = 5
    replaceable(env, 'implementer', partial_work='preserve')
    changed = []
    def alter(workspace):
        saved = env[1].delivery(JOB)
        saved['initial_repair']['dispatch'] = {'stage': 'implementer', 'after_attempt': 97}
        put(env[1], saved)
        changed.append(copy.deepcopy(saved['initial_repair']))
    env[3].hooks['implementer'] = alter
    attempt(env)
    assert changed
    assert env[1].delivery(JOB)['initial_repair'] == changed[0]
    assert writes(env)[:3] == (0, 0, 0)
    assert env[3].calls.count('implementer') == 1


@pytest.mark.parametrize('point', ['first', 'ignored', 'obsolete', 'exhausted'])
def test_feedback_reads_do_not_replace_newer_limits(delivery, monkeypatch, point):
    env = delivery
    publish(env)
    saved = env[1].delivery(JOB)
    saved['repair_limit'] = 0 if point == 'exhausted' else 3
    put(env[1], saved)
    env[2].findings = [finding(env)]
    repair(env)
    if point == 'ignored':
        env[3].replies['diff_reviewer'] = 'VERDICT: REJECT'
    original, calls, changed = env[2].feedback, [], []
    def feedback(*args):
        snapshot = original(*args)
        calls.append(True)
        if len(calls) == (1 if point == 'first' else 2):
            newer = env[1].delivery(JOB)
            newer['repair_limit'] = 0 if point != 'exhausted' else 1
            put(env[1], newer)
            changed.append(copy.deepcopy(newer))
            if point == 'obsolete':
                snapshot = replace(snapshot, findings=())
        return snapshot
    monkeypatch.setattr(env[2], 'feedback', feedback)
    before = writes(env)
    attempt(env)
    assert changed
    current = env[1].delivery(JOB)
    assert current == changed[0]
    assert not current.get('repairs') and writes(env) == before


def test_wrong_second_feedback_sha_keeps_receipt_reusable(delivery, monkeypatch):
    env = delivery
    publish(env)
    f = finding(env)
    env[2].findings = [f]
    repair(env)
    original, calls = env[2].feedback, []
    def feedback(*args):
        snapshot = original(*args)
        calls.append(True)
        return replace(snapshot, sha='f' * 40) if len(calls) == 2 else snapshot
    monkeypatch.setattr(env[2], 'feedback', feedback)
    result = attempt(env)
    assert result['error_code'] == 'HeadMismatch'
    assert result['feedback_pending'] == f.key
    assert result['feedback_receipts'][f.key]['status'] == 'verifying'
    assert not result.get('repairs')
    before = env[3].calls.count('diff_reviewer')
    monkeypatch.setattr(env[2], 'feedback', original)
    result = submit(env)
    assert result['status'] == 'published', result
    assert len(result['repairs']) == 1
    assert env[3].calls.count('diff_reviewer') == before + 1  # new diff only; cached verifier reused


@pytest.mark.parametrize('point', ['publication', 'watchdog', 'verifier'])
def test_lost_settlement_ack_failure_keeps_later_state(handoff, monkeypatch, point):
    env = handoff
    if point == 'verifier':
        publish(env)
        env[2].findings = [finding(env)]
    lost, changed = [], []
    save, finish, record = env[1].save_delivery, env[1].finish_run, Delivery._record_failure
    def saving(job, data, *args, **kwargs):
        answer = save(job, data, *args, **kwargs)
        trigger = (point == 'publication' and data.get('status') == 'published' and data.get('draft_url')
                   or point == 'watchdog' and data.get('watchdog_statuses', {}).get('tests', {}).get('id'))
        if trigger and not lost:
            lost.append(True)
            raise sqlite3.OperationalError('fixture lost acknowledgement')
        return answer
    def finishing(job, *args, **kwargs):
        answer = finish(job, *args, **kwargs)
        if point == 'verifier' and ':feedback:' in job and not lost:
            lost.append(True)
            raise sqlite3.OperationalError('fixture lost acknowledgement')
        return answer
    def recording(self, job, data, lease, exc):
        if lost:
            newer = self.store.delivery(job)
            newer['repair_limit'] = 0
            put(self.store, newer)
            changed.append(copy.deepcopy(newer))
        return record(self, job, data, lease, exc)
    monkeypatch.setattr(env[1], 'save_delivery', saving)
    monkeypatch.setattr(env[1], 'finish_run', finishing)
    monkeypatch.setattr(Delivery, '_record_failure', recording)
    attempt(env)
    assert lost and changed
    assert env[1].delivery(JOB) == changed[-1]


@pytest.mark.parametrize('limit', [True, .5, -1, '3'])
def test_invalid_saved_limit_never_charges_or_resets(delivery, limit):
    env = delivery
    publish(env)
    saved = env[1].delivery(JOB)
    saved['repair_limit'] = limit
    put(env[1], saved)
    env[2].findings = [finding(env)]
    repair(env)
    stages, before = env[1].stages(JOB), writes(env)
    result = attempt(env)
    assert result['status'] == 'blocked'
    assert not result.get('repairs') and not result.get('repair')
    assert env[1].stages(JOB) == stages and writes(env) == before


@pytest.mark.parametrize('limit', [0, True, .5, -1])
def test_admission_transaction_enforces_its_own_budget(delivery, monkeypatch, limit):
    env = delivery
    publish(env)
    env[2].findings = [finding(env)]
    repair(env)
    start, reached = env[1].start_repair, []
    def admission(job, proposed, owner, **kwargs):
        saved = env[1].delivery(job)
        saved['repair_limit'] = limit
        put(env[1], saved)
        proposed['repair_limit'] = limit
        reached.append((env[1].stages(job), writes(env)))
        return start(job, proposed, owner, expected=saved)
    monkeypatch.setattr(env[1], 'start_repair', admission)
    result = attempt(env)
    assert reached
    assert not result.get('repairs') and not result.get('repair')
    assert env[1].stages(JOB) == reached[0][0] and writes(env) == reached[0][1]


def test_post_author_marker_does_not_erase_a_newer_delivery(delivery, monkeypatch):
    from contextlib import contextmanager
    env = delivery
    env[0].projects['demo'].initial_max_repairs = 5
    replaceable(env, 'implementer', partial_work='preserve')
    original, changed, git_after = Delivery._marked_git, [], []
    git = Delivery._git
    @contextmanager
    def marked(self, data, lease, operation, **kwargs):
        if operation == 'post-author' and not changed:
            newer = self.store.delivery(JOB)
            newer['initial_repair']['dispatch'] = {'stage': 'implementer', 'after_attempt': 97}
            put(self.store, newer)
            changed.append(copy.deepcopy(newer))
        with original(self, data, lease, operation, **kwargs):
            yield
    def observe(self, *args, **kwargs):
        if changed:
            git_after.append(args)
        return git(self, *args, **kwargs)
    monkeypatch.setattr(Delivery, '_marked_git', marked)
    monkeypatch.setattr(Delivery, '_git', observe)
    attempt(env)
    assert changed
    assert env[1].delivery(JOB) == changed[0]
    assert not git_after
