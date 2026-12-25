"""Failure and cleanup branches beside the root feedback controls: none may replace a newer record."""
import copy
import sqlite3
from dataclasses import replace

import pytest

from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked
from test_baseline_drain import prepare_reset
from test_delivery import delivery, submit
from test_feedback import finding, publish
from test_gate_drain import JOB
from test_root_feedback_fences import attempt, put, writes
from test_watchdog_status import handoff


def newer(env, seen):
    saved = env[1].delivery(JOB)
    saved['repair_limit'] = 0
    put(env[1], saved)
    seen.append(copy.deepcopy(saved))


@pytest.mark.parametrize('point', ['review-read', 'draft-read', 'push', 'wrong-draft', 'status-post'])
def test_provider_refusal_keeps_newer_publication_record(handoff, monkeypatch, point):
    env, seen = handoff, []
    scm = env[2]
    name = {'review-read': 'get_issue', 'draft-read': 'find_draft', 'push': 'push',
            'wrong-draft': 'publish', 'status-post': 'publish_status'}[point]
    original = getattr(scm, name)

    def refuse(*args, **kwargs):
        if seen or point == 'review-read' and not (env[1].delivery(JOB) or {}).get('reviewed_sha'):
            return original(*args, **kwargs)
        if point == 'wrong-draft':
            draft = original(*args, **kwargs)
            newer(env, seen)
            return replace(draft, sha='f' * 40)
        newer(env, seen)
        raise StageBlocked('fixture provider refusal', 'SCMFailed')
    monkeypatch.setattr(scm, name, refuse)
    attempt(env)
    assert len(seen) == 1 and env[1].delivery(JOB) == seen[0]


@pytest.mark.parametrize('mode', ['zero-budget', 'enrolled'])
def test_signaled_post_author_git_keeps_newer_record(delivery, monkeypatch, mode):
    env, seen, git = delivery, [], Delivery._git
    if mode == 'enrolled':
        env[0].projects['demo'].initial_max_repairs = 5

    def killed(self, workspace, *args, **kwargs):
        if not seen and self.store.delivery(JOB).get('git_timeout', {}).get('operation') == 'post-author':
            newer(env, seen)
            exc = StageBlocked('fixture Git killed', 'GitFailed')
            exc.signaled = True
            raise exc
        return git(self, workspace, *args, **kwargs)
    monkeypatch.setattr(Delivery, '_git', killed)
    attempt(env)
    assert seen and env[1].delivery(JOB) == seen[0]
    assert writes(env)[:3] == (0, 0, 0)


@pytest.mark.parametrize('mode', ['zero-budget', 'enrolled'])
def test_failed_baseline_clear_keeps_newer_record(delivery, monkeypatch, mode):
    env, seen, marked = delivery, [], []
    prepare_reset(env, mode)
    save = env[1].save_delivery

    def saving(job, data, **kwargs):
        if data.get('git_timeout', {}).get('operation') == 'stage-baseline':
            marked.append(True)
        elif marked and not seen:
            newer(env, seen)
            raise sqlite3.OperationalError('fixture failed marker clear')
        return save(job, data, **kwargs)
    monkeypatch.setattr(env[1], 'save_delivery', saving)
    attempt(env)
    saved = env[1].delivery(JOB)
    # Settling a stage may update its own dispatch; the marker and the newer limit must survive.
    assert seen and saved['repair_limit'] == 0 and saved['git_timeout'] == seen[0]['git_timeout']
    assert env[3].calls.count('implementer') == 0


def pending_verifier(env, monkeypatch):
    """Publish, then stop with an unstarted verifier whose finding has since disappeared."""
    publish(env)
    f = finding(env)
    env[2].findings = [f]
    execute = env[-1].execute_stage

    def stop(*args, **kwargs):
        if ':feedback:' in args[1]:
            raise KeyboardInterrupt
        return execute(*args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(env[-1], 'execute_stage', stop)
        with pytest.raises(KeyboardInterrupt):
            submit(env)
    env[2].findings = []
    return f.key, f'{JOB}:feedback:{f.key}'


@pytest.mark.parametrize('point', ['changed-parent', 'rolled-back', 'lost-reply'])
def test_obsolete_receipt_and_verifier_settle_together(delivery, monkeypatch, point):
    env = delivery
    key, child = pending_verifier(env, monkeypatch)
    before, save, seen = env[1].stages(child), env[1].save_delivery, []

    def saving(job, data, **kwargs):
        if kwargs.get('retire') and not seen:
            if point == 'changed-parent':
                newer(env, seen)
            else:
                seen.append(True)
                if point == 'lost-reply':
                    save(job, data, **kwargs)
                raise sqlite3.OperationalError('fixture save failed')
        return save(job, data, **kwargs)
    monkeypatch.setattr(env[1], 'save_delivery', saving)
    result = attempt(env)
    saved = env[1].delivery(JOB)
    assert seen
    if point == 'lost-reply':
        assert saved['feedback_receipts'][key]['status'] == 'obsolete' and 'feedback_pending' not in saved
        assert env[1].stages(child)[0].error_code == 'ObsoleteFinding'
    else:
        assert saved['feedback_pending'] == key and saved['feedback_receipts'][key]['status'] == 'verifying'
        assert env[1].stages(child) == before
        if point == 'changed-parent':
            assert saved == seen[0]
        else:
            assert result['error_code'] == 'OperationalError'
    result = submit(env)
    assert result['status'] == 'published', result
    assert result['feedback_receipts'][key]['status'] == 'obsolete'
    assert env[1].stages(child)[0].error_code == 'ObsoleteFinding'
