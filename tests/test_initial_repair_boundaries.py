"""Regression cases from independent initial-repair boundary review."""

from pathlib import Path
import time

import pytest

from test_delivery import delivery, submit, new_head
from test_initial_repair import initial, reopen, saved_rejection
from test_autofix import autofix, ready, discover_one
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.scm import git
from oh_factory.state import StateStore


@pytest.mark.parametrize('role', ['planner', 'plan_reviewer', 'implementer', 'diff_reviewer'])
def test_repeated_submit_preserves_uncertain_writer(initial, role):
    d = initial[0]
    def stop(_):
        raise KeyboardInterrupt
    d[3].hooks[role] = stop
    with pytest.raises(KeyboardInterrupt):
        submit(d)
    d = reopen(initial)
    del d[3].hooks[role]
    calls = list(d[3].calls)
    for _ in range(3):
        assert submit(d)['error_code'] == 'WorkspaceDrainRequired'
        assert d[3].calls == calls
        assert next(r for r in d[1].stages('demo:issue-3') if r.stage == role).status == 'running'


@pytest.mark.parametrize('reviewer', ['plan_reviewer', 'diff_reviewer'])
def test_unattributed_edit_after_reservation_never_reaches_author(initial, monkeypatch, reviewer):
    d = initial[0]
    original = d[1].start_initial_repair
    def stop(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt
    d[3].replies[reviewer] = 'fix inaccurate value\nVERDICT: REJECT'
    monkeypatch.setattr(d[1], 'start_initial_repair', stop)
    with pytest.raises(KeyboardInterrupt):
        submit(d)
    saved = d[1].delivery('demo:issue-3')
    workspace = Path(saved['workspace'])
    (workspace / 'outside.txt').write_text('unattributed edit')
    d = reopen(initial)
    d[3].replies[reviewer] = 'VERDICT: APPROVE'
    calls = list(d[3].calls)
    result = submit(d)
    assert result['error_code'] == 'DirtyWorkspace'
    assert result['initial_repair']['receipts'] == saved['initial_repair']['receipts']
    assert d[3].calls == calls
    assert (workspace / 'outside.txt').read_text() == 'unattributed edit'


@pytest.mark.parametrize('change,code', [('commit', 'HeadMismatch'), ('untracked', 'DirtyWorkspace')])
def test_plan_checkout_change_preserves_evidence_and_budget(initial, change, code):
    d = initial[0]
    def review(workspace):
        if change == 'commit':
            new_head(workspace)
        else:
            (workspace / 'outside.txt').write_text('unattributed')
        d[3].replies['plan_reviewer'] = 'problem\nVERDICT: REJECT'
    d[3].hooks['plan_reviewer'] = review
    result = submit(d)
    assert result['error_code'] == code
    assert result['initial_repair']['receipts'] == []
    assert d[3].calls == ['planner', 'plan_reviewer']
    assert all(r.status == 'completed' for r in d[1].stages(result['job_id'])[:2])


@pytest.mark.parametrize('changed_base', [None, 'a' * 40])
def test_missing_or_changed_ordinary_base_does_not_charge_repair(initial, changed_base):
    d = initial[0]
    def review(_):
        d[2].base_heads[d[0].projects['demo'].base_branch] = changed_base
        d[3].replies['plan_reviewer'] = 'problem\nVERDICT: REJECT'
    d[3].hooks['plan_reviewer'] = review
    result = submit(d)
    assert result['error_code'] == 'HeadMismatch'
    assert result['initial_repair']['receipts'] == []
    assert d[3].calls == ['planner', 'plan_reviewer']


@pytest.mark.parametrize('pause_at', ["UPDATE stages SET status='pending'", 'UPDATE deliveries SET data='])
def test_lease_expiry_rolls_back_reservation_and_invalidations(initial, monkeypatch, pause_at):
    expected = saved_rejection(initial, monkeypatch)
    store = initial[0][1]
    job = 'demo:issue-3'
    before = store.stages(job)
    assert store.claim(job, 'worker', 0.25)
    paused = []
    def pause(query):
        if not paused and query.startswith(pause_at):
            paused.append(True)
            time.sleep(.35)
    store.db.set_trace_callback(pause)
    try:
        with pytest.raises(StageBlocked) as error:
            StateStore.start_initial_repair(store, job, 'worker', 'plan_reviewer', expected,
                                           source_snapshot=store.delivery(job)['issue_snapshot'])
        assert error.value.code == 'LeaseLost'
    finally:
        store.db.set_trace_callback(None)
    assert paused
    assert store.delivery(job)['initial_repair']['receipts'] == []
    assert store.stages(job) == before


def test_current_and_historical_checks_do_not_expose_credentials(initial, monkeypatch):
    d, prompts, factory = initial
    cfg, store, scm, agents, _ = d
    monkeypatch.setenv('FIXTURE_SECRET', 'opaque-demo-value')
    cfg.projects['demo'].checks = ['echo "$FIXTURE_SECRET"; test -f fixed.txt']
    def implementation(workspace):
        if agents.calls.count('implementer') == 2:
            (workspace / 'fixed.txt').write_text('fixed')
    agents.hooks['implementer'] = implementation
    d = cfg, store, scm, agents, Coordinator(cfg, store, factory, skip_preflight=True)
    result = submit(d)
    assert result['status'] == 'dry-run'
    for role in ('implementer', 'diff_reviewer'):
        prompt = [p for name, p in prompts if name == role][-1]
        assert 'opaque-demo-value' not in prompt
        assert 'Historical repair evidence' in prompt
    assert result['checks']['results'][0]['stdout'] == 'opaque-demo-value\n'


def test_never_started_implementation_intent_resumes_without_drain(initial, monkeypatch):
    d = initial[0]
    cfg, store, scm, agents, _ = d
    def review(_):
        agents.replies['diff_reviewer'] = ('fix it\nVERDICT: REJECT'
            if agents.calls.count('diff_reviewer') == 1 else 'VERDICT: APPROVE')
    agents.hooks['diff_reviewer'] = review
    original = store.save_delivery
    def stop(job, data, **kwargs):
        original(job, data, **kwargs)
        policy = data.get('initial_repair', {})
        if policy.get('receipts') and policy.get('dispatch', {}).get('stage') == 'implementer':
            raise KeyboardInterrupt
    monkeypatch.setattr(store, 'save_delivery', stop)
    with pytest.raises(KeyboardInterrupt):
        submit(d)
    dispatch = store.delivery('demo:issue-3')['initial_repair']['dispatch']
    row = next(r for r in store.stages('demo:issue-3') if r.stage == 'implementer')
    assert row.status == 'pending' and row.attempts == dispatch['after_attempt'] == 1
    d = reopen(initial)
    agents.hooks['implementer'] = lambda workspace: (workspace / 'new.txt').write_text('revised')
    assert submit(d)['status'] == 'dry-run'
    assert agents.calls.count('implementer') == 2


def test_new_autofix_source_between_validation_and_claim_preserves_evidence(autofix, monkeypatch):
    f, sandbox, scm, agents, base = autofix
    f.p.initial_max_repairs = 5
    f.p.publication = 'dry-run'
    f.policy.max_outstanding = 1
    finding, number = ready(autofix, discover_one(autofix))
    original = f.store.start_initial_repair
    def transfer(*args, **kwargs):
        (base / 'README').write_text('Changed base')
        git(base, 'commit', '-am', 'docs: adjust readme')
        f.discover()
        assert f.store.finding(finding['fingerprint'])['source_sha'] == git(base, 'rev-parse', 'HEAD')
        return original(*args, **kwargs)
    monkeypatch.setattr(f.store, 'start_initial_repair', transfer)
    agents.replies['plan_reviewer'] = 'needs revision\nVERDICT: REJECT'
    result = f.c.submit('demo', number)
    assert result['error_code'] == 'StaleVerification'
    assert result['initial_repair']['receipts'] == []
    assert all(r.status == 'completed' for r in f.store.stages(result['job_id'])[:2])
