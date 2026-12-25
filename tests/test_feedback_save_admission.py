"""A superseded dispatch or unconfirmed feedback save must not replace newer work."""
import copy
import sqlite3
from dataclasses import replace

import pytest

from oh_factory import coordinator as coordinator_module
from oh_factory.delivery import Delivery
from test_delivery import delivery
from test_feedback import finding, publish
from test_gate_drain import JOB
from test_root_feedback_fences import attempt, put, writes
from test_writer_handoff import replaceable


@pytest.mark.parametrize('point', ['ci', 'preview', 'pending', 'ignored', 'obsolete', 'empty'])
@pytest.mark.parametrize('committed', [False, True])
def test_unknown_feedback_save_keeps_newer_record(delivery, monkeypatch, point, committed):
    env = delivery
    publish(env)
    saved = env[1].delivery(JOB)
    saved['repair_limit'] = 2
    put(env[1], saved)
    if point != 'empty':
        env[2].findings = [finding(env)]
    if point == 'preview':
        env[0].projects['demo'].publication = 'dry-run'
    if point == 'ignored':
        env[3].replies['diff_reviewer'] = 'VERDICT: REJECT'
    read, polls = env[2].feedback, []
    def feedback(*args):
        result = read(*args)
        polls.append(True)
        return replace(result, findings=()) if point == 'obsolete' and len(polls) == 2 else result
    monkeypatch.setattr(env[2], 'feedback', feedback)

    save, active, seen, calls = env[1].save_delivery, [], [], []
    original = Delivery._feedback
    def entering(self, *args, **kwargs):
        active.append(True)
        return original(self, *args, **kwargs)
    def saving(job, data, **kwargs):
        expected = kwargs.get('expected') or {}
        if active and 'ci' in data and not data.get('git_timeout') and not expected.get('git_timeout'):
            calls.append(True)
            ordinal = {'ci': 1, 'preview': 1, 'pending': 2, 'ignored': 3, 'obsolete': 3, 'empty': 2}[point]
            if len(calls) == ordinal and not seen:
                if committed:
                    save(job, data, **kwargs)
                newer = env[1].delivery(JOB)
                newer['repair_limit'] = 0
                put(env[1], newer)
                seen.append(copy.deepcopy(newer))
                raise sqlite3.OperationalError('fixture unconfirmed feedback save')
        return save(job, data, **kwargs)
    monkeypatch.setattr(Delivery, '_feedback', entering)
    monkeypatch.setattr(env[1], 'save_delivery', saving)
    before = writes(env)
    attempt(env)
    assert len(seen) == 1
    assert env[1].delivery(JOB) == seen[0]
    assert not env[1].delivery(JOB).get('repairs')
    assert writes(env) == before


@pytest.mark.parametrize('role,policy', [
    ('planner', 'preserve'), ('plan_reviewer', 'preserve'), ('implementer', 'preserve'),
    ('diff_reviewer', 'preserve'), ('implementer', 'reset'),
])
def test_dispatch_replaced_during_preflight_starts_no_attempt(delivery, monkeypatch, role, policy):
    env = delivery
    env[0].projects['demo'].initial_max_repairs = 5
    replaceable(env, role, partial_work=policy)
    env[-1].skip_preflight = False
    changed = []
    def preflight(name, profile, environ):
        if name == role:
            saved = env[1].delivery(JOB)
            saved['initial_repair']['dispatch'] = {'stage': role, 'after_attempt': 97}
            put(env[1], saved)
            changed.append(copy.deepcopy(saved))
    monkeypatch.setattr(coordinator_module, 'check_profile', preflight)
    attempt(env)
    assert len(changed) == 1
    assert env[1].delivery(JOB) == changed[0]
    row = next(r for r in env[1].stages(JOB) if r.stage == role)
    assert row.status == 'pending' and row.attempts == 0
    assert role not in env[3].calls and 'alternate' not in env[3].calls
