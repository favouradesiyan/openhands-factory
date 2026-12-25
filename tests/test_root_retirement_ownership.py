"""Retiring a feedback child must use the parent's lease, not another job's."""
import pytest
from oh_factory.errors import StageBlocked
from test_delivery import delivery
from test_feedback import publish
from test_gate_drain import JOB


def test_delivery_save_cannot_retire_another_owners_child(delivery):
    env = delivery
    publish(env)
    store = env[1]
    child = 'other:feedback:' + 'f' * 64
    store.seed_job(child, 'demo', 'other task', [dict(stage='diff_reviewer', role='diff_reviewer', profile='diff_reviewer', model='other-reviewer')])
    assert store.claim('other', 'other-owner', 60)
    assert store.claim(JOB, 'this-owner', 60)
    before = store.stages(child)
    saved = store.delivery(JOB)
    with pytest.raises(StageBlocked):
        store.save_delivery(JOB, dict(saved), owner='this-owner', expected=saved,
                            retire=(child, 'ObsoleteFinding', 'other finding'))
    assert store.stages(child) == before
    assert store.delivery(JOB) == saved
