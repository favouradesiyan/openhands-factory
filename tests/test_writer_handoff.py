"""A turn that may have written keeps its stage running until an operator attests the drain (#26)."""
from pathlib import Path
import sqlite3
import threading

import pytest

from conftest import reconcile_delivery
from oh_factory import coordinator as coordinator_module
from oh_factory.config import AcpProfile, ApiProfile
from oh_factory.delivery import Delivery
from oh_factory.errors import ConfigError, StageBlocked, StateReconciliationError
from oh_factory.fallback import ProviderFailure
from oh_factory.state import StateStore
from test_delivery import delivery, submit
from test_feedback import finding, interrupted_repair, publish, repair, restart
from test_lease_ownership import snapshot
from test_lease_recovery import attest

JOB = 'demo:issue-3'
DRAIN = 'WorkspaceDrainRequired'
FAILURES = {
    'transient': lambda: ProviderFailure('PRIVATE', 'ProviderUnavailable', transient=True),
    'quota': lambda: ProviderFailure('PRIVATE', 'UsageLimit'),
    'timeout': lambda: StageBlocked('turn timed out', 'ACPTimeout'),
    'crash': lambda: RuntimeError('executor connection lost'),
}


def replaceable(delivery, role, **options):
    """Give the role a retry allowance and an alternate, i.e. every automatic successor."""
    cfg = delivery[0]
    cfg.profiles[role] = AcpProfile(kind='acp', provider='codex', model=cfg.profiles[role].model,
                                    fallback=['alternate'], num_retries=2, retry_backoff=0, **options)
    cfg.profiles['alternate'] = AcpProfile(kind='acp', provider='codex', model='alternate-model')


def prepare(delivery, path):
    """Advance to one of the four delivery paths and return the role about to run."""
    if path == 'enrolled':
        delivery[0].projects['demo'].initial_max_repairs = 5
    elif path in ('repair', 'feedback'):
        publish(delivery)
        delivery[2].findings = [finding(delivery)]
        repair(delivery)
    role = 'diff_reviewer' if path == 'feedback' else 'implementer'
    replaceable(delivery, role)
    return role


def fail(delivery, role, kind, partial=False):
    def stop(workspace):
        if partial:
            (workspace / 'partial.txt').write_text('uncertain writer output')
        raise FAILURES[kind]()
    delivery[3].hooks[role] = stop
    return submit(delivery)


def stage(store, job, name):
    return next(row for row in store.stages(job) if row.stage == name)


def history(store, item):
    return [dict(row) for row in store.attempt_log(item['job_id'], item['stage'])]


@pytest.mark.parametrize('path,kind', [
    ('legacy', 'transient'), ('legacy', 'quota'), ('legacy', 'timeout'), ('legacy', 'crash'),
    ('enrolled', 'timeout'), ('enrolled', 'crash'),
    ('repair', 'quota'), ('repair', 'crash'),
    ('feedback', 'transient'), ('feedback', 'crash'),
])
def test_uncertain_turn_has_no_successor_across_retry_resubmit_restart_and_tick(delivery, path, kind):
    role = prepare(delivery, path)
    cfg, store, scm, agents, _ = delivery
    pushes, before = scm.pushes, agents.calls.count(role)
    stopped = fail(delivery, role, kind, partial=path != 'feedback')
    assert stopped['status'] == 'blocked'
    assert stopped['error_code'] == ('RuntimeError' if kind == 'crash' else DRAIN)
    assert agents.calls.count(role) == before + 1 and 'alternate' not in agents.calls

    item, = stopped['interrupted_items']
    assert item['stage'] == role and (':feedback:' in item['job_id']) == (path == 'feedback')
    row = stage(store, item['job_id'], role)
    assert row.status == 'running' and row.attempts == item['attempt']
    outcomes = [a['outcome'] for a in history(store, item) if a['attempt'] == item['attempt']]
    assert outcomes.count('uncertain') == 1 and not {'retry', 'fallback', 'blocked'}.intersection(outcomes)
    assert bool(store.circuit(role)) == (kind == 'quota')

    calls, logged = list(agents.calls), history(store, item)
    delivery = restart(delivery)
    store, coordinator = delivery[1], delivery[-1]
    assert coordinator.tick('demo', scm) is None
    for _ in range(2):
        assert submit(delivery)['error_code'] == DRAIN
    assert coordinator.tick('demo', scm) is None
    assert agents.calls == calls and scm.pushes == pushes and history(store, item) == logged
    assert stage(store, item['job_id'], role) == row
    saved = store.delivery(JOB)
    assert len(saved.get('repairs', [])) == (path == 'repair')
    assert not any('resume_attempts' in entry for entry in saved.get('repairs', []))
    assert saved.get('initial_repair', {}).get('receipts', []) == []
    store.close()


@pytest.mark.parametrize('path', ['legacy', 'enrolled', 'repair', 'feedback'])
def test_attested_drain_admits_one_successor_with_history_and_budget(delivery, path):
    role = prepare(delivery, path)
    # Reviewers and enrolled authors can only be reconciled on a clean checkout.
    stopped = fail(delivery, role, 'timeout', partial=path in ('legacy', 'repair'))
    store, agents = delivery[1], delivery[3]
    item, = stopped['interrupted_items']
    logged = history(store, item)
    reconcile_delivery(delivery)
    assert 'interrupted_items' not in store.delivery(JOB)
    agents.hooks.pop(role)
    if path in ('repair', 'feedback'):
        repair(delivery)
    result = submit(delivery)
    assert result['status'] == ('published' if path in ('repair', 'feedback') else 'dry-run'), result
    row = stage(store, item['job_id'], role)
    assert row.status == 'completed' and row.attempts == item['attempt'] + 1
    assert 'alternate' not in agents.calls
    assert history(store, item)[:len(logged)] == logged
    assert len(result.get('repairs', [])) == (path in ('repair', 'feedback'))
    assert result.get('initial_repair', {}).get('receipts', []) == []
    if path in ('legacy', 'repair'):
        assert (Path(result['workspace']) / 'partial.txt').read_text() == 'uncertain writer output'


def test_reset_policy_never_erases_uncertain_work(delivery):
    replaceable(delivery, 'implementer', partial_work='reset')
    stopped = fail(delivery, 'implementer', 'timeout', partial=True)
    _, store, _, agents, _ = delivery
    partial = Path(stopped['workspace']) / 'partial.txt'
    assert stopped['error_code'] == DRAIN and 'alternate' not in agents.calls
    for _ in range(2):
        assert partial.read_text() == 'uncertain writer output'
        assert store.contributing_models(JOB, 'implementer') == ['implementation-model']
        delivery = restart(delivery)
        store = delivery[1]
        assert submit(delivery)['error_code'] == DRAIN
    reconcile_delivery(delivery)
    agents.hooks.clear()
    assert submit(delivery)['status'] == 'dry-run'
    assert partial.read_text() == 'uncertain writer output'
    store.close()


def test_failed_failure_receipt_still_gates_after_reopen(delivery, monkeypatch):
    replaceable(delivery, 'implementer')
    store, agents = delivery[1], delivery[3]
    event = store._stage_event

    def busy(job, name, kind):
        if kind == 'uncertain':
            raise sqlite3.OperationalError('fixture database is locked')
        event(job, name, kind)
    monkeypatch.setattr(store, '_stage_event', busy)
    assert fail(delivery, 'implementer', 'timeout')['error_code'] == 'OperationalError'
    assert not any(a['outcome'] == 'uncertain' for a in store.attempt_log(JOB, 'implementer'))
    calls = list(agents.calls)
    delivery = restart(delivery)
    assert submit(delivery)['error_code'] == DRAIN
    assert stage(delivery[1], JOB, 'implementer').status == 'running' and agents.calls == calls
    delivery[1].close()


def test_reconciliation_refusals_leave_the_gate_unchanged(delivery):
    replaceable(delivery, 'implementer')
    fail(delivery, 'implementer', 'crash', partial=True)
    store = delivery[1]
    factory = Delivery(delivery[-1], 'demo', delivery[2])
    before = snapshot(store)
    manifest = factory.reconcile_interrupted(JOB)
    with pytest.raises(ConfigError, match='explicit evidence'):
        factory.reconcile_interrupted(JOB, manifest)
    stale = attest(factory.reconcile_interrupted(JOB))
    stale['items'][0]['attempt'] += 1
    with pytest.raises(ConfigError, match='manifest changed'):
        factory.reconcile_interrupted(JOB, stale)
    assert store.claim(JOB, 'live-coordinator', 3600)
    with pytest.raises(StageBlocked) as refused:
        factory.reconcile_interrupted(JOB, attest(manifest))
    assert refused.value.code == 'LeaseActive'
    store.release(JOB, 'live-coordinator')
    assert snapshot(store) == before


@pytest.mark.parametrize('kind', ['timeout', 'crash'])
def test_tick_after_reconciliation_keeps_existing_resume_policy(delivery, kind):
    role = prepare(delivery, 'repair')
    fail(delivery, role, kind)
    _, _, scm, agents, coordinator = delivery
    calls = list(agents.calls)
    assert coordinator.tick('demo', scm) is None and agents.calls == calls
    reconcile_delivery(delivery)
    repair(delivery)
    result = coordinator.tick('demo', scm)
    if kind == 'crash':
        # An ordinary exception is not a resumable code once settled; it needs an explicit submit.
        assert result is None and agents.calls == calls
        result = submit(delivery)
    else:
        assert result['repairs'][0]['resume_attempts'] == 1
    assert result['status'] == 'published' and len(result['repairs']) == 1
    assert scm.pushes == 2


def test_resume_checks_the_finding_owned_delivery_job(delivery, monkeypatch):
    delivery, _ = interrupted_repair(delivery, monkeypatch)
    store = delivery[1]
    factory = Delivery(delivery[-1], 'demo', delivery[2])
    data = store.delivery(JOB)
    assert factory.can_resume_repair(data)
    owner = 'demo:issue-9'
    store.seed_job(owner, 'demo', 'task', [dict(stage='implementer', role='implementer', profile='implementer')])
    monkeypatch.setattr(factory, '_repair_checkpoint', lambda saved: True)
    monkeypatch.setattr(store, 'finding', lambda fingerprint: {'delivery_job': owner})
    assert factory.can_resume_repair(data)
    store.start_attempt(owner, 'implementer')
    assert not factory.can_resume_repair(data)
    store.close()


def test_write_after_attestation_blocks_the_successor(delivery):
    replaceable(delivery, 'implementer')
    fail(delivery, 'implementer', 'timeout', partial=True)
    agents = delivery[3]
    late = Path(reconcile_delivery(delivery)['workspace']) / 'late.txt'
    agents.hooks.clear()
    calls = list(agents.calls)
    late.write_text('the attestation was wrong')
    assert submit(delivery)['error_code'] == DRAIN
    assert agents.calls == calls
    late.unlink()
    assert submit(delivery)['status'] == 'dry-run'


def test_late_writer_never_overlaps_a_successor(delivery):
    """The worker outlives its turn; only its exit plus an attestation admits a successor."""
    replaceable(delivery, 'implementer')
    _, _, scm, agents, coordinator = delivery
    release, wrote, workers = threading.Event(), threading.Event(), []

    def detach(workspace):
        def write_late():
            if release.wait(30):
                (workspace / 'late.txt').write_text('from the abandoned turn')
                wrote.set()
        worker = threading.Thread(target=write_late)
        workers.append(worker)
        worker.start()
        raise FAILURES['timeout']()

    agents.hooks['implementer'] = detach
    try:
        stopped = submit(delivery)
        assert stopped['error_code'] == DRAIN
        late, calls = Path(stopped['workspace']) / 'late.txt', list(agents.calls)
        overlaps = []
        agents.hooks['implementer'] = lambda workspace: overlaps.append(workers[0].is_alive())
        assert submit(delivery)['error_code'] == DRAIN
        assert coordinator.tick('demo', scm) is None
        assert workers[0].is_alive() and not late.exists() and agents.calls == calls
        release.set()
        workers[0].join(10)
        assert not workers[0].is_alive() and wrote.is_set()
        # The factory cannot observe that exit, so it still waits for the operator.
        assert submit(delivery)['error_code'] == DRAIN and agents.calls == calls
        reconcile_delivery(delivery)
        assert submit(delivery)['status'] == 'dry-run'
        assert overlaps == [False] and late.read_text() == 'from the abandoned turn'
    finally:
        release.set()
        for worker in workers:
            worker.join(10)
    assert len(workers) == 1 and not workers[0].is_alive()


@pytest.mark.parametrize('kind,code,first', [('acp', 'ACPSpawnError', DRAIN),
                                             ('api', 'ApiKeyMissing', 'ApiKeyMissing')])
def test_constructor_failure_is_not_proof_of_no_contribution(delivery, kind, code, first):
    cfg, store, _, agents, coordinator = delivery
    if kind == 'acp':
        replaceable(delivery, 'implementer')
    else:
        cfg.profiles['implementer'].fallback = ['alternate']
        cfg.profiles['alternate'] = ApiProfile(kind='api', model='alternate-model')
    built = []

    def factory(name, *args):
        built.append(name)
        if name == 'implementer':
            raise StageBlocked('executor construction failed', code)
        return agents.factory(name, *args)
    coordinator.executor_factory = factory
    assert submit(delivery)['error_code'] == first
    assert built.count('implementer') == 1 and 'alternate' not in built
    assert stage(store, JOB, 'implementer').status == 'running'
    delivery = restart(delivery)
    store, calls = delivery[1], list(agents.calls)
    assert submit(delivery)['error_code'] == DRAIN and agents.calls == calls
    # Settling it records an unknown author, which later independent review still refuses.
    reconcile_delivery(delivery)
    assert submit(delivery)['error_code'] == 'ModelIdentityMissing'
    assert store.contributing_models(JOB, 'implementer') == [None, 'implementation-model']
    store.close()


@pytest.mark.parametrize('boundary', ['model', 'persistence'])
def test_failure_after_the_turn_returned_is_gated(delivery, monkeypatch, boundary):
    _, store, _, agents, coordinator = delivery
    role = 'plan_reviewer' if boundary == 'model' else 'implementer'
    if boundary == 'model':
        def factory(name, *args):
            agent = agents.factory(name, *args)
            run = agent.run_stage

            def substituted(*args, **kwargs):
                result = run(*args, **kwargs)
                if name == role:
                    result.metadata['model'] = 'plan-model'
                return result
            agent.run_stage = substituted
            return agent
        coordinator.executor_factory = factory
    else:
        complete = store.complete

        def busy(job, name, *args, **kwargs):
            if name == role:
                raise sqlite3.OperationalError('fixture database is locked')
            return complete(job, name, *args, **kwargs)
        monkeypatch.setattr(store, 'complete', busy)
    if boundary == 'persistence':
        with pytest.raises(StateReconciliationError, match='cannot confirm stage completion'):
            submit(delivery)
        assert stage(store, JOB, role).status == 'running'
        assert store.interrupted_items(JOB, store.delivery(JOB))[0]['stage'] == role
    else:
        stopped = submit(delivery)
        assert stopped['error_code'] == 'ModelConflict'
        assert stopped['interrupted_items'][0]['stage'] == role
    calls = list(agents.calls)
    delivery = restart(delivery)
    assert submit(delivery)['error_code'] == DRAIN and agents.calls == calls
    delivery[1].close()


def no_contribution(kind):
    error = FAILURES[kind]()
    error.stage_metadata = {'contributed': False, 'model': None, 'models': []}
    return error


@pytest.mark.parametrize('kind,partial_work,author', [
    ('transient', 'preserve', 'implementer'), ('quota', 'preserve', 'alternate'),
    ('quota', 'reset', 'alternate'),
])
def test_proven_no_contribution_still_retries_and_falls_back(delivery, kind, partial_work, author):
    replaceable(delivery, 'implementer', partial_work=partial_work)
    cfg, store, _, agents, _ = delivery

    def unavailable_once(_):
        if agents.calls.count('implementer') == 1:
            raise no_contribution(kind)
    agents.hooks.update(implementer=unavailable_once,
                        alternate=lambda workspace: (workspace / 'answer.txt').write_text('42\n'))
    result = submit(delivery)
    assert result['status'] == 'dry-run' and 'interrupted_items' not in result
    assert stage(store, JOB, 'implementer').profile == author
    assert store.contributing_models(JOB, 'implementer') == [cfg.profiles[author].model]


def test_restart_during_proven_backoff_needs_no_drain(delivery):
    replaceable(delivery, 'implementer')
    agents, coordinator = delivery[3], delivery[-1]

    def unavailable_once(_):
        if agents.calls.count('implementer') == 1:
            raise no_contribution('transient')

    def interrupt(delay, lease):
        raise KeyboardInterrupt
    agents.hooks['implementer'] = unavailable_once
    coordinator._wait = interrupt
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    delivery = restart(delivery)
    assert stage(delivery[1], JOB, 'implementer').status == 'pending'
    assert submit(delivery)['status'] == 'dry-run'
    assert agents.calls.count('implementer') == 2
    delivery[1].close()


def test_preflight_failure_before_any_attempt_needs_no_drain(delivery, monkeypatch):
    _, store, _, agents, coordinator = delivery
    replaceable(delivery, 'implementer')
    coordinator.skip_preflight = False

    def login_required(name, *unused):
        if name in ('implementer', 'alternate'):
            raise StageBlocked('login required', 'ACPAuthRequired')
    monkeypatch.setattr(coordinator_module, 'check_profile', login_required)
    stopped = submit(delivery)
    assert stopped['error_code'] == 'ACPAuthRequired' and 'interrupted_items' not in stopped
    assert stage(store, JOB, 'implementer').attempts == 0
    monkeypatch.setattr(coordinator_module, 'check_profile', lambda *unused: None)
    assert submit(delivery)['status'] == 'dry-run'
    assert agents.calls.count('implementer') == 1


@pytest.mark.parametrize('job,status', [
    (JOB, 'running'), (JOB + ':feedback:' + 'a' * 64, 'running'),
    ('autofix:demo:' + 'a' * 32 + ':hunter', 'blocked'), ('manual', 'blocked'),
])
def test_only_delivery_governed_stages_keep_running(tmp_path, job, status):
    store = StateStore(tmp_path / 'state.db')
    store.save_delivery(JOB, {'status': 'running'})
    store.seed_job(job, 'demo', 'task', [dict(stage='worker', role='implementer', profile='p')])
    store.start_attempt(job, 'worker')
    store.block_run(job, 'worker', 'RuntimeError', 'lost')
    row, = store.stages(job)
    assert (row.status, row.error_code) == (status, 'RuntimeError')
    assert store.attempt_log(job, 'worker')[-1]['outcome'] == ('uncertain' if status == 'running' else 'blocked')
    assert tuple(store.db.execute('SELECT status,error_code FROM runs WHERE job_id=?', (job,)).fetchone()) == (
        'blocked', 'RuntimeError')
    assert bool(store.interrupted_items(JOB)) == (status == 'running')
    store.close()
