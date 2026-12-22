"""Regression cases from independent initial-repair boundary review."""

from pathlib import Path
from dataclasses import replace
import sqlite3
import threading
import time

import pytest

from test_delivery import delivery, submit, new_head
from test_initial_repair import initial, reopen, saved_rejection
from test_autofix import autofix, ready, discover_one
from oh_factory import coordinator
from oh_factory.config import AcpProfile
from oh_factory.coordinator import Coordinator
from oh_factory.delivery import Delivery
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


def test_missing_ordinary_base_does_not_charge_repair(initial):
    d = initial[0]
    def review(_):
        d[2].base_heads[d[0].projects['demo'].base_branch] = None
        d[3].replies['plan_reviewer'] = 'problem\nVERDICT: REJECT'
    d[3].hooks['plan_reviewer'] = review
    result = submit(d)
    assert result['error_code'] == 'HeadMismatch'
    assert result['initial_repair']['receipts'] == []
    assert d[3].calls == ['planner', 'plan_reviewer']


@pytest.mark.parametrize('reviewer', ['plan_reviewer', 'diff_reviewer'])
@pytest.mark.parametrize('restart', [False, True])
def test_ordinary_base_advance_keeps_pinned_input_and_repair_history(initial, monkeypatch, reviewer, restart):
    d, prompts, _ = initial
    cfg, store, scm, agents, _ = d
    old_base = []
    def review(workspace):
        if agents.calls.count(reviewer) == 1:
            base = scm.base_heads[cfg.projects['demo'].base_branch]
            old_base.append(base)
            scm.base_heads[cfg.projects['demo'].base_branch] = git(
                workspace, 'commit-tree', f'{base}^{{tree}}', '-p', base, '-m', 'Concurrent base update')
            agents.replies[reviewer] = 'Keep the expected answer.\nVERDICT: REJECT'
        else:
            agents.replies[reviewer] = 'VERDICT: APPROVE'
    agents.hooks[reviewer] = review
    agents.hooks['implementer'] = lambda workspace: (workspace / 'revision.txt').write_text(
        str(agents.calls.count('implementer')))
    if restart:
        reserve = store.start_initial_repair
        def crash(*args, **kwargs):
            reserve(*args, **kwargs)
            raise KeyboardInterrupt
        monkeypatch.setattr(store, 'start_initial_repair', crash)
        with pytest.raises(KeyboardInterrupt):
            submit(d)
        receipt = store.delivery('demo:issue-3')['initial_repair']['receipts'][0]
        d = reopen(initial)
    result = submit(d)
    assert result['status'] == 'dry-run', result.get('error')
    assert result['base_sha'] == old_base[0]
    assert result['base_sha'] != scm.base_heads[cfg.projects['demo'].base_branch]
    assert result['initial_repair']['limit'] == 5
    assert len(result['initial_repair']['receipts']) == 1
    if restart:
        assert result['initial_repair']['receipts'][0] == receipt
    assert result['checks']['sha'] == result['reviewed_sha']
    assert result['checks']['status'] == 'passed'
    assert agents.calls.count(reviewer) == 2
    assert 'Keep the expected answer.' in [p for role, p in prompts if role == reviewer][-1]
    assert scm.pushes == scm.creates == 0


def test_resume_saved_base_mismatch_consumes_rejection_once(initial, monkeypatch):
    d = initial[0]
    agents = d[3]
    agents.replies['plan_reviewer'] = 'Address this finding.\nVERDICT: REJECT'
    def old_guard(*args, **kwargs):
        raise StageBlocked('base changed before initial repair admission', 'HeadMismatch')
    with monkeypatch.context() as patch:
        patch.setattr(Delivery, '_initial_failure', old_guard)
        blocked = submit(d)
    assert blocked['error_code'] == 'HeadMismatch'
    assert blocked['initial_repair']['receipts'] == []
    base = blocked['base_sha']
    d[2].base_heads[d[0].projects['demo'].base_branch] = git(
        Path(blocked['workspace']), 'commit-tree', f'{base}^{{tree}}', '-p', base, '-m', 'Concurrent base update')
    d = reopen(initial)
    agents.replies['plan_reviewer'] = 'VERDICT: APPROVE'
    result = submit(d)
    assert result['status'] == 'dry-run'
    assert result['base_sha'] == base
    assert result['initial_repair']['receipts'][0]['input']['output'] == 'Address this finding.\nVERDICT: REJECT'
    assert len(result['initial_repair']['receipts']) == 1
    assert agents.calls.count('planner') == agents.calls.count('plan_reviewer') == 2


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
    cfg.projects['demo'].checks = ["printf '%s\\n' opaque-demo-value; test -f fixed.txt"]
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


@pytest.mark.parametrize('change', ['checks', 'requirements'])
@pytest.mark.parametrize('record_drain_first', [False, True])
def test_drain_requirement_survives_intervening_errors(initial, change, record_drain_first):
    d = initial[0]
    def crash(_):
        raise KeyboardInterrupt
    d[3].hooks['plan_reviewer'] = crash
    with pytest.raises(KeyboardInterrupt):
        submit(d)
    d = reopen(initial)
    del d[3].hooks['plan_reviewer']
    calls = list(d[3].calls)
    if record_drain_first:
        assert submit(d)['error_code'] == 'WorkspaceDrainRequired'
    project, issue = d[0].projects['demo'], d[2].issues[3]
    checks = project.checks
    if change == 'checks':
        project.checks = ['true']
    else:
        d[2].issues[3] = replace(issue, body='Changed requirements')
    stopped = submit(d)
    assert stopped['initial_repair']['drain_required']
    assert next(r for r in d[1].stages('demo:issue-3') if r.stage == 'plan_reviewer').status == 'running'
    project.checks, d[2].issues[3] = checks, issue
    assert submit(d)['error_code'] == 'WorkspaceDrainRequired'
    assert d[3].calls == calls


@pytest.mark.parametrize('work', ['clean', 'external', 'retained'])
def test_failed_author_requires_clean_attributed_retry(initial, work):
    d = initial[0]
    agents = d[3]
    def review(_):
        agents.replies['diff_reviewer'] = ('fix output\nVERDICT: REJECT'
            if agents.calls.count('diff_reviewer') == 1 else 'VERDICT: APPROVE')
    def fail(workspace):
        if agents.calls.count('implementer') == 2:
            if work == 'retained':
                (workspace / 'partial.txt').write_text('uncertain writer output')
            raise RuntimeError('executor outcome has no drain contract')
    agents.hooks.update(implementer=fail, diff_reviewer=review)
    stopped = submit(d)
    assert stopped['error_code'] == 'RuntimeError'
    assert 'clean_retry' not in stopped['initial_repair']
    workspace = Path(stopped['workspace'])
    if work == 'external':
        (workspace / 'unattributed.txt').write_text('outside author')
    calls = list(agents.calls)
    result = submit(reopen(initial))
    # The drain gate now precedes the cleanliness check for every kind of leftover work.
    assert result['error_code'] == 'WorkspaceDrainRequired'
    assert agents.calls == calls
    assert result['initial_repair']['receipts'] == stopped['initial_repair']['receipts']
    assert git(workspace, 'rev-parse', 'HEAD') == stopped['initial_repair']['owned_head']


@pytest.mark.parametrize('external_edit', [False, True])
def test_proven_no_contribution_can_retry_only_clean_owned_checkout(initial, external_edit):
    d, prompts, original_factory = initial
    agents = d[3]
    def factory(*args):
        agent = original_factory(*args)
        original_run = agent.run_stage
        def run(*args, **kwargs):
            try:
                return original_run(*args, **kwargs)
            except StageBlocked as exc:
                if exc.code == 'ApiAuthRequired':
                    exc.stage_metadata = {'contributed': False, 'model': None, 'models': []}
                raise
        agent.run_stage = run
        return agent
    d[4].executor_factory = factory
    def review(_):
        agents.replies['diff_reviewer'] = ('fix output\nVERDICT: REJECT'
            if agents.calls.count('diff_reviewer') == 1 else 'VERDICT: APPROVE')
    def implement(workspace):
        if agents.calls.count('implementer') == 2:
            error = StageBlocked('no provider response', 'ApiAuthRequired')
            raise error
        if agents.calls.count('implementer') > 2:
            (workspace / 'fixed.txt').write_text('repair')
    agents.hooks.update(implementer=implement, diff_reviewer=review)
    stopped = submit(d)
    assert stopped['initial_repair']['clean_retry'] == {'proof_version': 1, 'stage': 'implementer', 'attempt': 2}
    if external_edit:
        (Path(stopped['workspace']) / 'unattributed.txt').write_text('external')
    calls = list(agents.calls)
    result = submit(reopen(initial))
    assert result['initial_repair']['receipts'] == stopped['initial_repair']['receipts']
    if external_edit:
        assert result['error_code'] == 'DirtyWorkspace'
        assert agents.calls == calls
    else:
        assert result['status'] == 'dry-run'
        assert agents.calls.count('implementer') == 3
        assert 'clean_retry' not in result['initial_repair']


def test_reader_wait_happens_before_reservation_lease_check(initial, monkeypatch):
    expected = saved_rejection(initial, monkeypatch)
    store = initial[0][1]
    job = 'demo:issue-3'
    before = store.stages(job)
    assert store.db.execute('PRAGMA journal_mode').fetchone()[0] == 'delete'
    assert store.claim(job, 'worker', .35)
    reader = sqlite3.connect(store.path, check_same_thread=False)
    reader.execute('BEGIN')
    reader.execute('SELECT * FROM stages').fetchall()
    release = threading.Timer(.65, reader.close)
    release.start()
    try:
        with pytest.raises(StageBlocked) as error:
            StateStore.start_initial_repair(store, job, 'worker', 'plan_reviewer', expected,
                                           source_snapshot=store.delivery(job)['issue_snapshot'])
        assert error.value.code == 'LeaseLost'
    finally:
        release.join()
    assert store.delivery(job)['initial_repair']['receipts'] == []
    assert store.stages(job) == before


def _reject_once(agents):
    def review(_):
        agents.replies['diff_reviewer'] = ('fix output\nVERDICT: REJECT'
            if agents.calls.count('diff_reviewer') == 1 else 'VERDICT: APPROVE')
    agents.hooks['diff_reviewer'] = review

@pytest.mark.parametrize('primary_contributed', [False, True])
def test_fallback_retry_requires_every_attempt_to_be_noncontributing(initial, primary_contributed):
    d, _, factory = initial
    cfg, store, scm, agents, c = d
    _reject_once(agents)
    cfg.profiles['implementer'] = AcpProfile(kind='acp', provider='codex',
        model='implementation-model', fallback=['alternate'], num_retries=0)
    cfg.profiles['alternate'] = AcpProfile(kind='acp', provider='codex', model='alternate-model')
    retry_entered, write_finished = threading.Event(), threading.Event()
    def implement(ws):
        n = agents.calls.count('implementer')
        if n == 2:
            def late_writer():
                if retry_entered.wait(8):
                    (ws / 'late.txt').write_text('from the earlier timed-out turn')
                    write_finished.set()
            if primary_contributed:
                threading.Thread(target=late_writer, daemon=True).start()
            raise StageBlocked('primary timed out during its turn', 'ACPTimeout')
        if n == 3:
            if primary_contributed:
                retry_entered.set()
                assert write_finished.wait(3)
            else:
                (ws / 'fix.txt').write_text('revision')
    agents.hooks['implementer'] = implement
    def with_fallback(name, profile, env):
        agent = factory(name, profile, env)
        if name == 'implementer' and not primary_contributed:
            original_run = agent.run_stage
            def primary(*args, **kwargs):
                try:
                    return original_run(*args, **kwargs)
                except StageBlocked as exc:
                    exc.stage_metadata = {'model': None, 'models': [], 'contributed': False}
                    raise
            agent.run_stage = primary
        if name == 'alternate':
            def no_turn(*args):
                err = StageBlocked('fallback could not authenticate', 'ACPAuthRequired')
                err.stage_metadata = {'model': None, 'models': [], 'contributed': False}
                raise err
            agent.run_stage = no_turn
        return agent
    c.executor_factory = with_fallback
    stopped = submit(d)
    p = stopped['initial_repair']
    assert stopped['error_code'] == ('WorkspaceDrainRequired' if primary_contributed else 'ACPAuthRequired')
    ws = Path(stopped['workspace'])
    assert git(ws, 'status', '--porcelain') == ''
    assert len(p['receipts']) == 1
    head = git(ws, 'rev-parse', 'HEAD')
    d = reopen(initial)
    result = submit(d)
    assert result['initial_repair']['receipts'] == p['receipts']
    if primary_contributed:
        assert 'clean_retry' not in p
        assert result['error_code'] == 'WorkspaceDrainRequired' and not retry_entered.is_set()
        assert git(ws, 'rev-parse', 'HEAD') == head
    else:
        assert p['clean_retry'] == {'proof_version': 1, 'stage': 'implementer', 'attempt': 3}
        assert result['status'] == 'dry-run'

def test_restart_of_proven_blocked_retry_before_new_attempt(initial, monkeypatch):
    d, _, _ = initial
    cfg, store, scm, agents, c = d
    _reject_once(agents)
    c.skip_preflight = False
    def preflight(name, *args):
        if name == 'implementer' and agents.calls.count('implementer') == 1:
            raise StageBlocked('preflight refused before the next attempt', 'ApiKeyMissing')
    monkeypatch.setattr(coordinator, 'check_profile', preflight)
    stopped = submit(d)
    assert stopped['initial_repair']['clean_retry'] == {'proof_version': 1, 'stage':'implementer','attempt':1}
    assert stopped['error_code'] == 'ApiKeyMissing'
    c.skip_preflight = True
    def implement(ws):
        if agents.calls.count('implementer') > 1:
            (ws / 'fix.txt').write_text('revision')
    agents.hooks['implementer'] = implement
    orig = store.save_delivery
    def interrupt(job, data, **kw):
        orig(job, data, **kw)
        if data.get('initial_repair',{}).get('dispatch') == {'stage':'implementer','after_attempt':1}:
            raise KeyboardInterrupt
    monkeypatch.setattr(store, 'save_delivery', interrupt)
    with pytest.raises(KeyboardInterrupt):
        submit(d)
    before = store.delivery('demo:issue-3')
    assert store.stages('demo:issue-3')[2].status == 'blocked' and store.stages('demo:issue-3')[2].attempts == 1
    d = reopen(initial)
    result = submit(d)
    assert result['initial_repair']['receipts'] == before['initial_repair']['receipts']
    assert result['status'] == 'dry-run'


@pytest.mark.parametrize('role', ['planner', 'plan_reviewer', 'implementer', 'diff_reviewer'])
@pytest.mark.parametrize('failure_kind', ['retry', 'fallback'])
def test_initial_uncertain_attempt_stops_before_another_executor(initial, role, failure_kind):
    from oh_factory.fallback import ProviderFailure
    d, _, _ = initial
    cfg, store, scm, agents, coord = d
    cfg.profiles[role] = AcpProfile(kind='acp', provider='codex', model=cfg.profiles[role].model,
        fallback=['alternate'], num_retries=1 if failure_kind == 'retry' else 0, retry_backoff=0)
    cfg.profiles['alternate'] = AcpProfile(kind='acp', provider='codex', model='alternate-model')
    def uncertain(_):
        raise ProviderFailure('provider failed during its turn', 'TransientError', transient=True)
    agents.hooks[role] = uncertain
    stopped = submit(d)
    assert stopped['error_code'] == 'WorkspaceDrainRequired'
    assert agents.calls.count(role) == 1 and 'alternate' not in agents.calls
    assert stopped['initial_repair']['drain_required']
    assert 'clean_retry' not in stopped['initial_repair']
    before = list(agents.calls)
    assert submit(reopen(initial))['error_code'] == 'WorkspaceDrainRequired'
    assert agents.calls == before


@pytest.mark.parametrize('role', ['planner', 'plan_reviewer', 'implementer', 'diff_reviewer'])
def test_unfinished_dispatch_checks_all_role_attempts(initial, monkeypatch, role):
    d = initial[0]
    store, agents, coord = d[1], d[3], d[4]
    original = coord.execute_stage
    def historical_dispatch(project, job, stage, *args, **kwargs):
        if stage == role:
            # Reproduce a prior runner crashing after an uncertain turn and a no-turn fallback.
            store.start_attempt(job, stage, lease=kwargs["lease"])
            store.stage_metadata(job, stage, {'model': 'uncertain-writer'}, lease=kwargs["lease"])
            store.start_attempt(job, stage, lease=kwargs["lease"])
            store.stage_metadata(job, stage, {'model': None, 'models': [], 'contributed': False}, lease=kwargs["lease"])
            raise KeyboardInterrupt
        return original(project, job, stage, *args, **kwargs)
    monkeypatch.setattr(coord, 'execute_stage', historical_dispatch)
    with pytest.raises(KeyboardInterrupt):
        submit(d)
    saved = store.delivery('demo:issue-3')
    row = next(r for r in store.stages('demo:issue-3') if r.stage == role)
    assert row.status == 'pending' and row.attempts == 2
    assert saved['initial_repair']['dispatch'] == {'stage': role, 'after_attempt': 0}
    before = list(agents.calls)
    stopped = submit(reopen(initial))
    assert stopped['error_code'] == 'WorkspaceDrainRequired'
    assert agents.calls == before
    assert stopped['initial_repair']['receipts'] == saved['initial_repair']['receipts']


@pytest.mark.parametrize('saved_intent', [False, True])
def test_legacy_clean_retry_receipt_cannot_authorize_dispatch(initial, saved_intent):
    d, _, original_factory = initial
    def factory(name, profile, env):
        agent = original_factory(name, profile, env)
        if name == 'implementer':
            def no_turn(*args, **kwargs):
                error = StageBlocked('no inference', 'ApiAuthRequired')
                error.stage_metadata = {'model': None, 'models': [], 'contributed': False}
                raise error
            agent.run_stage = no_turn
        return agent
    d[4].executor_factory = factory
    stopped = submit(d)
    proof = stopped['initial_repair']['clean_retry']
    assert proof == {'proof_version': 1, 'stage': 'implementer', 'attempt': 1}
    # Old draft receipts asserted only the last attempt and cannot prove the whole dispatch.
    saved = d[1].delivery('demo:issue-3')
    saved['initial_repair']['clean_retry'].pop('proof_version')
    if saved_intent:
        saved['initial_repair']['dispatch'] = {'stage': 'implementer', 'after_attempt': 1}
    d[1].save_delivery('demo:issue-3', saved)
    before = list(d[3].calls)
    resumed = submit(reopen(initial))
    assert resumed['error_code'] == 'WorkspaceDrainRequired'
    assert d[3].calls == before


def test_initial_dispatch_reconciliation_error_has_no_terminal_writes(initial, monkeypatch):
    from oh_factory.errors import StateReconciliationError
    d = initial[0]
    store = d[1]
    original = store.reconcile_model_identity
    snapshots = {}
    tables = ('runs', 'deliveries', 'stages', 'attempts', 'stage_events')
    calls = 0
    def reconcile(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            snapshots.update({name: [tuple(r) for r in store.db.execute(f'SELECT * FROM {name}')]
                              for name in tables})
            raise StateReconciliationError('fixture database busy before adoption')
        return original(*args, **kwargs)
    monkeypatch.setattr(store, 'reconcile_model_identity', reconcile)
    with pytest.raises(StateReconciliationError):
        submit(d)
    assert calls == 2 and not d[3].calls
    assert snapshots == {name: [tuple(r) for r in store.db.execute(f'SELECT * FROM {name}')]
                         for name in tables}


@pytest.mark.parametrize("code,retries,sdk,due", [
    ("UsageLimit", 2, False, True), ("ProviderUnavailable", 1, False, False),
    ("ProviderUnavailable", 0, False, True), ("ProviderUnavailable", 1, True, True),
])
def test_availability_never_releases_writer(initial, code, retries, sdk, due):
    from oh_factory.fallback import ProviderFailure

    d, _, factory = initial
    cfg, store, _, agents, coord = d
    cfg.profiles["planner"] = AcpProfile(kind="acp", provider="codex", model="plan-model",
                                         num_retries=retries, fallback=["alternate"])
    cfg.profiles["alternate"] = AcpProfile(kind="acp", provider="codex", model="other")
    constructed, paths = [], []

    def build(name, *args):
        constructed.append(name)
        return factory(name, *args)

    def uncertain(workspace):
        paths.append(workspace / "partial")
        paths[-1].write_text("retained")
        raise ProviderFailure("SECRET-FIXTURE", code, transient=True, sdk_retried=sdk)

    coord.executor_factory = build
    agents.hooks["planner"] = uncertain
    stopped = submit(d)
    job = stopped["job_id"]
    assert stopped["error_code"] == "WorkspaceDrainRequired"
    assert stopped["initial_repair"]["drain_required"] and not stopped["initial_repair"]["receipts"]
    assert store.stages(job)[0].fallback_reason is None
    assert store.contributing_models(job, "planner") == ["plan-model"]
    assert bool(store.circuit("planner")) == due
    outcomes = [a["outcome"] for a in store.attempt_log(job, "planner")]
    assert outcomes.count("circuit") == int(due) and not {"retry", "fallback"}.intersection(outcomes)
    assert store.db.execute("SELECT count(*) FROM stage_events WHERE event='circuit'").fetchone()[0] == int(due)
    assert "SECRET-FIXTURE" not in "\n".join(store.db.iterdump())
    assert submit(reopen(initial))["error_code"] == "WorkspaceDrainRequired"
    assert paths[0].read_text() == "retained" and constructed == agents.calls == ["planner"]


@pytest.mark.parametrize("legacy", [False, True])
def test_pre_dispatch_quota_discloses_only_actual_backup(initial, monkeypatch, capsys, legacy):
    from types import SimpleNamespace
    from oh_factory import cli
    from oh_factory.fallback import ProviderFailure
    from test_delivery import enable

    d, _, factory = initial
    cfg, store, scm, agents, coord = d
    enable(d)
    cfg.profiles["planner"] = AcpProfile(kind="acp", provider="codex", model="plan-model",
                                         fallback=["alternate"])
    cfg.profiles["alternate"] = AcpProfile(kind="acp", provider="codex", model="other")
    built = []

    def unavailable(prompt, workspace, model, on_conversation, persistence_dir):
        on_conversation("unavailable")
        failure = ProviderFailure("SECRET-FIXTURE", "UsageLimit")
        failure.stage_metadata = {"contributed": False}
        raise failure

    def build(name, *args):
        built.append(name)
        return SimpleNamespace(run_stage=unavailable) if name == "planner" else factory(name, *args)

    coord.executor_factory = build
    if legacy:
        raw = ("planner", time.time() + 900, "UsageLimit: planner: SECRET-FIXTURE")
        with store.db:
            store.db.execute("INSERT INTO profile_circuits VALUES (?,?,?)", raw)
    result = submit(d)
    job = result["job_id"]
    assert result["status"] == "published"
    assert [n for n in built if n in ("planner", "alternate")] == (
        ["alternate"] if legacy else ["planner", "alternate"])
    row = store.stages(job)[0]
    assert (row.profile, row.model, row.configured_profile, row.configured_model) == (
        "alternate", "other", "planner", "plan-model")
    assert row.conversation_id != "unavailable" and store.contributing_models(job, "planner") == ["other"]
    if legacy:
        assert row.fallback_reason == f"planner: unavailable until {raw[1]} (provider unavailable)"
        assert tuple(store.db.execute("SELECT * FROM profile_circuits").fetchone()) == raw
        assert store.circuits()[0]["reason"] == "provider unavailable"
        for table in ("attempts", "stage_events"):
            assert "SECRET-FIXTURE" not in repr(list(map(tuple, store.db.execute("SELECT * FROM " + table))))
    else:
        assert row.fallback_reason == "UsageLimit: planner: provider usage limit reached"
    outcomes = [r["outcome"] for r in store.attempt_log(job, "planner")]
    assert outcomes.count("fallback") == 1 and "circuit" not in outcomes
    monkeypatch.setattr(cli, "load_config", lambda _: cfg)
    cli._cmd_status(SimpleNamespace(job_id=job, config=None, state_db=None))
    status = capsys.readouterr().out
    for text in (status, scm.draft.body):
        assert "planner/plan-model" in text and "other" in text and row.fallback_reason in text
        assert "SECRET-FIXTURE" not in text


@pytest.mark.parametrize("stale", [False, True])
def test_initial_restart_during_pre_dispatch_backoff(initial, monkeypatch, stale):
    from oh_factory.fallback import ProviderFailure

    d, _, factory = initial
    cfg, store, _, agents, coord = d
    job = "demo:issue-3"
    cfg.profiles["planner"] = AcpProfile(kind="acp", provider="codex", model="plan-model", num_retries=1)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)

    def unavailable(*args):
        error = ProviderFailure("PRIVATE", "ProviderUnavailable", transient=True, retry_after=9)
        error.stage_metadata = {"contributed": False}
        raise error

    def build(name, *args):
        agent = factory(name, *args)
        assert name == "planner"
        agent.run_stage = unavailable
        return agent

    def interrupt(delay, lease):
        assert delay == 9
        raise KeyboardInterrupt

    coord.executor_factory = build
    coord._wait = interrupt
    with pytest.raises(KeyboardInterrupt):
        submit(d)
    row = store.stages(job)[0]
    assert row.status == "pending" and row.attempts == 1
    assert store.contributing_models(job, "planner") == [] and not store.circuits()
    assert [a["attempt"] for a in store.attempt_log(job, "planner") if a["outcome"] == "retry"] == [1]
    if stale:
        # A later pending attempt cannot borrow the earlier proof.
        store.start_attempt(job, "planner")
        store.stage_metadata(job, "planner", {"contributed": False})
    now += 3
    resumed = reopen(initial)
    waits = []
    resumed[-1]._wait = lambda delay, lease: waits.append(delay)
    result = submit(resumed)
    assert result["initial_repair"]["receipts"] == []
    if stale:
        assert result["error_code"] == "WorkspaceDrainRequired"
        assert not waits and not agents.calls
    else:
        assert result["status"] == "dry-run" and waits == [6]
        assert agents.calls.count("planner") == 1
        assert resumed[1].contributing_models(job, "planner") == ["plan-model"]
        assert "clean_retry" not in result["initial_repair"]


@pytest.mark.parametrize('boundary', ['crash', 'lease_loss'])
def test_initial_no_contribution_fallback_restart_retains_checkpoint(initial, monkeypatch, boundary):
    from oh_factory.fallback import ProviderFailure
    d, _, factory = initial
    cfg, store, scm, agents, coordinator = d
    cfg.profiles['planner'] = AcpProfile(kind='acp', provider='codex', model='plan-model',
                                       num_retries=0, fallback=['alternate'])
    cfg.profiles['alternate'] = AcpProfile(kind='acp', provider='codex', model='other')
    def build(name, *args):
        agent = factory(name, *args)
        if name == 'planner':
            def unavailable(*unused):
                error = ProviderFailure('PRIVATE', 'UsageLimit')
                error.stage_metadata = {'contributed': False}
                raise error
            agent.run_stage = unavailable
        return agent
    coordinator.executor_factory = build
    original = store.fallback
    def stop(*args, **kwargs):
        original(*args, **kwargs)
        if boundary == 'crash':
            raise KeyboardInterrupt
        with store.db:
            store.db.execute('UPDATE leases SET expires=0')
    monkeypatch.setattr(store, 'fallback', stop)
    with pytest.raises(KeyboardInterrupt if boundary == 'crash' else StageBlocked) as exc:
        submit(d)
    if boundary == 'lease_loss':
        assert exc.value.code == 'LeaseLost'
    job = 'demo:issue-3'
    before = store.delivery(job)
    assert store.stages(job)[0].status == 'pending'
    assert store.interrupted_items(job) == []
    assert before['initial_repair']['clean_retry'] == {'proof_version': 1, 'stage': 'planner', 'attempt': 1}
    history = [dict(r) for r in store.attempt_log(job, 'planner')]
    assert store.contributing_models(job, 'planner') == []
    resumed = reopen(initial)
    result = submit(resumed)
    assert result['status'] == 'dry-run'
    assert resumed[1].stages(job)[0].profile == 'alternate'
    assert resumed[1].contributing_models(job, 'planner') == ['other']
    assert result['initial_repair']['receipts'] == before['initial_repair']['receipts'] == []
    assert result['initial_repair']['limit'] == before['initial_repair']['limit']
    assert [dict(r) for r in resumed[1].attempt_log(job, 'planner')][:len(history)] == history
    assert agents.calls.count('alternate') == 1 and 'planner' not in agents.calls
