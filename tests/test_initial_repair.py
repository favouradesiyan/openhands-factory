"""Initial Delivery feedback revisions use one durable budget and immutable evidence."""

import json
import sqlite3
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from test_delivery import delivery, submit, new_head
from test_autofix import autofix, discover_one, ready
from conftest import fixture_command, reconcile_delivery
from oh_factory.config import AcpProfile
from oh_factory.coordinator import Coordinator
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.fallback import ProviderFailure
from oh_factory.scm import git
from oh_factory.state import StateStore
from oh_factory.redaction import Redactor


@pytest.fixture
def initial(delivery):
    cfg, store, scm, agents, coordinator = delivery
    cfg.projects['demo'].initial_max_repairs = 5
    prompts = []
    agents.progress_contract = True
    original = agents.factory

    def factory(name, profile, env):
        agent = original(name, profile, env)
        run = agent.run_stage

        def observed(prompt, *args, **kwargs):
            prompts.append((name, prompt))
            result = run(prompt, *args, **kwargs)
            # These lifecycle fixtures supply explicit reviewer evidence; protocol-negative
            # tests opt out rather than accidentally relying on a bare approval reroll.
            from oh_factory.delivery import approved
            from oh_factory.review_progress import findings, PREFIX
            if (agents.progress_contract and name.endswith('reviewer')
                    and (approved(result.output) or approved(result.output, 'REJECT'))):
                with sqlite3.connect(cfg.state_db) as db:
                    saved = db.execute('SELECT data FROM deliveries').fetchone()
                known = findings(json.loads(saved[0])['initial_repair'], name) if saved else []
                if known and PREFIX not in result.output:
                    report = {'dispositions': [{'id': item['id'],
                               'status': 'unresolved' if approved(result.output, 'REJECT') else 'reversed',
                               'evidence': 'Fixture check: the current acceptance case is explicitly re-evaluated.'}
                              for item in known], 'new_blockers': [], 'suggestions': []}
                    lines = result.output.rstrip().splitlines()
                    result = replace(result, output='\n'.join(lines[:-1] + [PREFIX + json.dumps(report), lines[-1]]))
            return result
        agent.run_stage = observed
        return agent

    coordinator.executor_factory = factory
    return delivery, prompts, factory


def reopen(initial):
    delivery, prompts, factory = initial
    cfg, old, scm, agents, _ = delivery
    old.close()
    store = StateStore(cfg.state_db)
    coordinator = Coordinator(cfg, store, factory, skip_preflight=True)
    return (cfg, store, scm, agents, coordinator)


def test_plan_reject_repairs_author_and_preserves_history(initial):
    delivery, prompts, _ = initial
    cfg, store, scm, agents, _ = delivery
    def review(_):
        count = agents.calls.count('plan_reviewer')
        agents.replies['plan_reviewer'] = f'finding-{count}\nVERDICT: REJECT' if count < 3 else 'VERDICT: APPROVE'
    agents.hooks['plan_reviewer'] = review
    result = submit(delivery)
    assert result['status'] == 'dry-run'
    receipts = result['initial_repair']['receipts']
    assert len(receipts) == 2
    assert [r['snapshots']['plan_reviewer']['attempts'] for r in receipts] == [1, 2]
    for role in ('planner', 'plan_reviewer'):
        text = [p for name, p in prompts if name == role][-1]
        assert text.index('finding-1') < text.index('finding-2')
        assert 'Historical repair evidence' in text
    completed = [a for a in store.attempt_log(result['job_id'], 'plan_reviewer') if a['outcome'] == 'completed']
    assert [a['attempt'] for a in completed] == [1, 2, 3]
    assert store.contributing_models(result['job_id'], 'planner') == ['plan-model']


@pytest.mark.parametrize('reviewer,author', [('plan_reviewer', 'planner'), ('diff_reviewer', 'implementer')])
def test_repair_history_keeps_numbers_and_redacts_rotated_credentials(initial, monkeypatch, reviewer, author):
    delivery, prompts, factory = initial
    cfg, store, scm, agents, _ = delivery
    cfg.projects['demo'].token_env = 'PUBLISHER_VALUE'
    cfg.profiles['planner'].api_key_env = 'MODEL_VALUE'
    old = {'PUBLISHER_VALUE': 'opaque-publisher-before', 'MODEL_VALUE': 'opaque-model-before',
           'PRIVATE_SECRET': 'opaque-secret-before'}
    new = {name: value.replace('before', 'after') for name, value in old.items()}
    monkeypatch.setenv('WORKERS', '2')
    monkeypatch.setenv('TIMEOUT', '30')
    for name, value in old.items():
        monkeypatch.setenv(name, value)
    coordinator = Coordinator(cfg, store, factory, skip_preflight=True)
    delivery = cfg, store, scm, agents, coordinator
    if reviewer == 'diff_reviewer':
        agents.hooks['implementer'] = lambda workspace: (workspace / 'revision.txt').write_text(
            str(agents.calls.count('implementer')))
    sha = '1234567890abcdef' * 4
    evidence = f'finding-2: expected 42, got 32; timeout 30; commit {sha}'
    def feedback(values):
        return (evidence + '\n' + ' '.join(values.values())
                + '\nhttps://user:url-password@example.invalid/path\n'
                'Authorization: Bearer header-credential\nVERDICT: REJECT')
    agents.replies[reviewer] = feedback(old)
    original = store.start_initial_repair
    def crash(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt
    monkeypatch.setattr(store, 'start_initial_repair', crash)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    # The dashboard deliberately keeps its stricter presentation policy.
    assert Redactor(store.db.execute('SELECT length,digest FROM redactions')).text('finding-2') != 'finding-2'
    for name, value in new.items():
        monkeypatch.setenv(name, value)
    continued = reopen((delivery, prompts, factory))
    def review(_):
        agents.replies[reviewer] = feedback(new) if agents.calls.count(reviewer) == 2 else 'VERDICT: APPROVE'
    agents.hooks[reviewer] = review
    result = submit(continued)
    assert result['status'] == 'dry-run', (result.get('error_code'), result.get('error'))
    assert result['initial_repair']['version'] == 2
    assert len(result['initial_repair']['receipts']) == 2
    for role in (author, reviewer):
        text = [prompt for name, prompt in prompts if name == role][-1]
        assert evidence in text
        for secret in [*old.values(), *new.values(), 'url-password', 'header-credential']:
            assert secret not in text
        assert '[REDACTED]' in text
    # Evidence remains intact in the archive; only the outgoing prompt is redacted.
    assert next(iter(old.values())) in json.dumps(result['initial_repair']['receipts'])


def test_unclassified_legacy_repair_history_cannot_resume(initial, monkeypatch):
    delivery = initial[0]
    store, agents = delivery[1], delivery[3]
    agents.replies['plan_reviewer'] = 'old feedback\nVERDICT: REJECT'
    original = store.start_initial_repair
    def crash(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt
    monkeypatch.setattr(store, 'start_initial_repair', crash)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    saved = store.delivery('demo:issue-3')
    saved['initial_repair']['version'] = 1
    store.save_delivery('demo:issue-3', saved)
    calls = list(agents.calls)
    continued = reopen(initial)
    result = submit(continued)
    assert result['error_code'] == 'InitialRepairConflict'
    assert agents.calls == calls
    assert result['initial_repair']['receipts'] == saved['initial_repair']['receipts']
    # Published deliveries also carry their history into later repair prompts.
    with pytest.raises(StageBlocked) as error:
        Delivery(continued[-1], 'demo', continued[2])._initial_history(saved)
    assert error.value.code == 'InitialRepairConflict'


def test_explicit_credential_names_override_public_env_exemptions(tmp_path):
    store = StateStore(tmp_path / 'state.db')
    store.capture_environment({'CI': '1', 'WORKERS': '2'}, credential_vars={'CI'})
    redactor = Redactor(store.db.execute('SELECT length,digest FROM prompt_redactions'))
    assert redactor.text('1') == '[REDACTED]'
    assert redactor.text('2') == '2'
    store.close()


def test_malformed_verdict_retries_only_reviewer(initial):
    delivery, prompts, _ = initial
    agents = delivery[3]
    def review(_):
        agents.replies['plan_reviewer'] = ('VERDICT: APPROVE\nMore text' if agents.calls.count('plan_reviewer') == 1
                                           else 'VERDICT: APPROVE')
    agents.hooks['plan_reviewer'] = review
    result = submit(delivery)
    assert result['status'] == 'dry-run'
    assert agents.calls.count('planner') == 1
    assert agents.calls.count('plan_reviewer') == 2
    assert result['initial_repair']['receipts'][0]['kind'] == 'format'
    assert result['initial_repair']['receipts'][0]['input']['input_sha'] == next(
        r.input_sha for r in delivery[1].stages(result['job_id']) if r.stage == 'plan_reviewer')


def test_five_total_reservations_and_restart_cannot_raise_limit(initial):
    delivery, _, factory = initial
    agents = delivery[3]
    agents.replies['plan_reviewer'] = 'fix the spec\nVERDICT: REJECT'
    result = submit(delivery)
    assert result['error_code'] == 'InitialRepairBudgetExhausted'
    assert agents.calls.count('planner') == 6
    assert [r['phase'] for r in result['initial_repair']['receipts']] == ['normal'] * 3 + ['buffer'] * 2
    continued = reopen(initial)
    before = list(agents.calls)
    continued[0].projects['demo'].initial_max_repairs = 1
    assert submit(continued)['error_code'] == 'InitialRepairBudgetExhausted'
    assert continued[-1].tick('demo', continued[2]) is None
    assert agents.calls == before
    assert continued[1].delivery(result['job_id'])['initial_repair']['limit'] == 5


@pytest.mark.parametrize('failure', ['checks', 'diff_reviewer'])
def test_code_repair_runs_new_checks_and_review(initial, failure):
    delivery, prompts, _ = initial
    cfg, store, scm, agents, _ = delivery
    if failure == 'checks':
        cfg.projects['demo'].checks = ['test -f fixed.txt']
    else:
        def review(_):
            agents.replies['diff_reviewer'] = ('fix requirement\nVERDICT: REJECT'
                if agents.calls.count('diff_reviewer') == 1 else 'VERDICT: APPROVE')
        agents.hooks['diff_reviewer'] = review
    def implement(workspace):
        if agents.calls.count('implementer') > 1:
            (workspace / 'fixed.txt').write_text('fixed')
    agents.hooks['implementer'] = implement
    result = submit(delivery)
    assert result['status'] == 'dry-run'
    assert agents.calls.count('planner') == agents.calls.count('plan_reviewer') == 1
    assert agents.calls.count('implementer') == 2
    receipt = result['initial_repair']['receipts'][0]
    assert receipt['stage'] == failure
    rejected_sha = receipt['input'].get('sha', receipt['input'].get('input_sha'))
    assert receipt['checks']['sha'] == rejected_sha
    assert rejected_sha != result['checks']['sha'] == result['reviewed_sha']
    assert git(Path(result['workspace']), 'rev-parse', 'HEAD^') == rejected_sha
    for role in ('implementer', 'diff_reviewer'):
        prompt = [p for name, p in prompts if name == role][-1]
        assert 'Historical repair evidence' in prompt
        assert ('fix requirement' if failure == 'diff_reviewer' else 'test -f fixed.txt') in prompt


@pytest.mark.parametrize('after_claim', [False, True])
def test_completed_rejection_crash_reopens_once(initial, monkeypatch, after_claim):
    delivery, _, _ = initial
    store, agents = delivery[1], delivery[3]
    agents.replies['plan_reviewer'] = 'first finding\nVERDICT: REJECT'
    original = store.start_initial_repair
    def crash(*args, **kwargs):
        if after_claim:
            original(*args, **kwargs)
        raise KeyboardInterrupt
    monkeypatch.setattr(store, 'start_initial_repair', crash)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    continued = reopen(initial)
    agents.replies['plan_reviewer'] = 'VERDICT: APPROVE'
    result = submit(continued)
    assert result['status'] == 'dry-run'
    assert len(result['initial_repair']['receipts']) == 1
    assert agents.calls.count('planner') == 2


def saved_rejection(initial, monkeypatch):
    delivery, _, _ = initial
    store, agents = delivery[1], delivery[3]
    agents.replies['plan_reviewer'] = 'finding\nVERDICT: REJECT'
    def crash(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(store, 'start_initial_repair', crash)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    row = next(r for r in store.stages('demo:issue-3') if r.stage == 'plan_reviewer')
    expected = {k: getattr(row, k) for k in ('attempts', 'input_sha', 'evidence_id', 'output')}
    return expected


def test_two_connections_claim_same_failure_once(initial, monkeypatch):
    expected = saved_rejection(initial, monkeypatch)
    delivery = initial[0]
    store = delivery[1]
    assert store.claim('demo:issue-3', 'worker', 60)
    barrier, results, errors = threading.Barrier(2), [], []
    def claim():
        own = StateStore(store.path)
        try:
            barrier.wait()
            results.append(own.start_initial_repair('demo:issue-3', 'worker', 'plan_reviewer', expected,
                source_snapshot=own.delivery('demo:issue-3')['issue_snapshot']))
        except BaseException as exc:
            errors.append(exc)
        finally:
            own.close()
    workers = [threading.Thread(target=claim) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
    assert not errors and len(results) == 2
    assert len(store.delivery('demo:issue-3')['initial_repair']['receipts']) == 1
    assert all(len(r['initial_repair']['receipts']) == 1 for r in results)


def test_expired_owner_cannot_reserve_or_invalidate(initial, monkeypatch):
    expected = saved_rejection(initial, monkeypatch)
    store = initial[0][1]
    assert store.claim('demo:issue-3', 'worker', 60)
    with store.db:
        store.db.execute('UPDATE leases SET expires=0')
    with pytest.raises(StageBlocked) as failure:
        StateStore.start_initial_repair(store, 'demo:issue-3', 'worker', 'plan_reviewer', expected,
            source_snapshot=store.delivery('demo:issue-3')['issue_snapshot'])
    assert failure.value.code == 'LeaseLost'
    assert not store.delivery('demo:issue-3')['initial_repair']['receipts']
    assert next(r for r in store.stages('demo:issue-3') if r.stage == 'plan_reviewer').status == 'completed'


@pytest.mark.parametrize('changed_evidence', [False, True])
def test_commit_crash_recognizes_exact_tree_and_parent(initial, monkeypatch, changed_evidence):
    delivery = initial[0]
    original = Delivery._git
    def crash(self, workspace, *args):
        result = original(self, workspace, *args)
        if args[0] == 'commit':
            raise KeyboardInterrupt
        return result
    monkeypatch.setattr(Delivery, '_git', crash)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    monkeypatch.setattr(Delivery, '_git', original)
    continued = reopen(initial)
    if changed_evidence:
        with continued[1].db:
            continued[1].db.execute("UPDATE stages SET evidence_id='different' WHERE stage='implementer'")
    # The crash cannot prove that the commit's Git exited, so recovery now starts with a drain.
    assert submit(continued)['error_code'] == 'WorkspaceDrainRequired'
    reconcile_delivery(continued)
    result = submit(continued)
    if changed_evidence:
        assert result['error_code'] == 'HeadMismatch'
    else:
        assert result['status'] == 'dry-run'
    assert continued[3].calls.count('implementer') == 1


def test_changed_head_after_claim_blocks_before_author(initial, monkeypatch):
    delivery = initial[0]
    original = delivery[1].start_initial_repair
    delivery[3].replies['diff_reviewer'] = 'fix it\nVERDICT: REJECT'
    def crash(*args, **kwargs):
        result = original(*args, **kwargs)
        new_head(Path(result['workspace']))
        raise KeyboardInterrupt
    monkeypatch.setattr(delivery[1], 'start_initial_repair', crash)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    continued = reopen(initial)
    before = list(continued[3].calls)
    assert submit(continued)['error_code'] == 'HeadMismatch'
    assert continued[3].calls == before


def test_unfinished_writer_reopen_requires_drain(initial):
    delivery = initial[0]
    delivery[3].hooks['implementer'] = lambda _: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    continued = reopen(initial)
    before = list(continued[3].calls)
    assert submit(continued)['error_code'] == 'WorkspaceDrainRequired'
    assert continued[3].calls == before


def test_legacy_rejection_is_not_silently_enrolled(delivery):
    delivery[3].replies['plan_reviewer'] = 'VERDICT: REJECT'
    assert submit(delivery)['error_code'] == 'ReviewRejected'
    delivery[0].projects['demo'].initial_max_repairs = 5
    result = submit(delivery)
    assert result['error_code'] == 'ReviewRejected'
    assert 'initial_repair' not in result
    assert delivery[3].calls.count('planner') == 1


def test_exception_after_claim_preserves_atomic_state(initial, monkeypatch):
    delivery = initial[0]
    store, agents = delivery[1], delivery[3]
    agents.replies['plan_reviewer'] = 'finding\nVERDICT: REJECT'
    original = store.start_initial_repair
    def lost_reply(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('reply lost')
    monkeypatch.setattr(store, 'start_initial_repair', lost_reply)
    result = submit(delivery)
    assert result['error_code'] == 'RuntimeError'
    assert len(result['initial_repair']['receipts']) == 1
    assert all(r.status == 'pending' for r in store.stages(result['job_id']))
    continued = reopen(initial)
    agents.replies['plan_reviewer'] = 'VERDICT: APPROVE'
    assert submit(continued)['status'] == 'dry-run'
    assert agents.calls.count('planner') == 2


def test_unknown_author_and_original_reviewer_are_preserved(initial, monkeypatch):
    expected = saved_rejection(initial, monkeypatch)
    store = initial[0][1]
    with store.db:
        store.db.execute("UPDATE stages SET models='[null,\"plan-model\"]' WHERE role='planner'")
        store.db.execute("UPDATE stages SET model_identity_source='acp_config_option_response' WHERE role='plan_reviewer'")
    before = next(r for r in store.stages('demo:issue-3') if r.stage == 'plan_reviewer')
    assert store.claim('demo:issue-3', 'worker', 60)
    result = StateStore.start_initial_repair(store, 'demo:issue-3', 'worker', 'plan_reviewer', expected,
        source_snapshot=store.delivery('demo:issue-3')['issue_snapshot'])
    assert store.contributing_models('demo:issue-3', 'planner') == [None, 'plan-model']
    snapshot = result['initial_repair']['receipts'][0]['snapshots']['plan_reviewer']
    assert (snapshot['model'], snapshot['profile'], snapshot['conversation_id']) == (
        before.model, before.profile, before.conversation_id)
    assert snapshot['output'] == expected['output']
    assert snapshot['model_identity_source'] == 'acp_config_option_response'
    reviewer = next(r for r in store.stages('demo:issue-3') if r.stage == 'plan_reviewer')
    assert reviewer.models == '[]' and reviewer.model_identity_source is None
    assert reviewer.identity_version == snapshot['identity_version'] == 1


def test_provider_retry_allowance_is_per_initial_revision(initial):
    delivery, _, original_factory = initial
    cfg, store, scm, agents, coordinator = delivery
    def factory(*args):
        agent = original_factory(*args)
        original_run = agent.run_stage
        def run(*args, **kwargs):
            try:
                return original_run(*args, **kwargs)
            except ProviderFailure as exc:
                exc.stage_metadata = {"model": None, "models": [], "contributed": False}
                raise
        agent.run_stage = run
        return agent
    coordinator.executor_factory = factory
    cfg.profiles['planner'] = AcpProfile(kind='acp', provider='codex', model='plan-model',
        command=fixture_command(), num_retries=1, retry_backoff=0)
    def planner(_):
        if agents.calls.count('planner') % 2:
            raise ProviderFailure('temporary', 'TransientError', transient=True)
    def reviewer(_):
        agents.replies['plan_reviewer'] = ('finding\nVERDICT: REJECT'
            if agents.calls.count('plan_reviewer') == 1 else 'VERDICT: APPROVE')
    agents.hooks.update(planner=planner, plan_reviewer=reviewer)
    result = submit(delivery)
    assert result['status'] == 'dry-run'
    assert len(result['initial_repair']['receipts']) == 1
    assert agents.calls.count('planner') == 4
    retries = [json.loads(a['detail']) for a in store.attempt_log(result['job_id'], 'planner')
               if a['outcome'] == 'retry']
    assert [r['initial_revision'] for r in retries] == [0, 1]


def test_failed_check_cannot_donate_unreviewed_changes(initial):
    delivery = initial[0]
    delivery[0].projects['demo'].checks = ['echo changed > answer.txt; exit 1']
    result = submit(delivery)
    assert result['error_code'] == 'DirtyWorkspace'
    assert not result['initial_repair']['receipts']
    assert delivery[3].calls.count('implementer') == 1


def test_changed_checks_do_not_reuse_policy_or_receipts(initial, monkeypatch):
    saved_rejection(initial, monkeypatch)
    continued = reopen(initial)
    continued[0].projects['demo'].checks = ['echo changed']
    before = list(continued[3].calls)
    result = submit(continued)
    assert result['error_code'] == 'InitialRepairConflict'
    assert continued[3].calls == before


def test_budget_is_shared_across_plan_check_and_diff(initial):
    delivery = initial[0]
    cfg, _, _, agents, _ = delivery
    cfg.projects['demo'].initial_max_repairs = 2
    cfg.projects['demo'].checks = ['test -f fixed.txt']
    def review(_):
        agents.replies['plan_reviewer'] = ('finding\nVERDICT: REJECT'
            if agents.calls.count('plan_reviewer') == 1 else 'VERDICT: APPROVE')
    def implement(workspace):
        if agents.calls.count('implementer') > 1:
            (workspace / 'fixed.txt').write_text('fixed')
    agents.hooks.update(plan_reviewer=review, implementer=implement)
    agents.replies['diff_reviewer'] = 'still wrong\nVERDICT: REJECT'
    result = submit(delivery)
    assert result['error_code'] == 'InitialRepairBudgetExhausted'
    assert [r['stage'] for r in result['initial_repair']['receipts']] == ['plan_reviewer', 'checks']
    assert agents.calls.count('implementer') == 2


def test_stale_failure_cannot_consume_reservation(initial, monkeypatch):
    expected = saved_rejection(initial, monkeypatch)
    store = initial[0][1]
    assert store.claim('demo:issue-3', 'worker', 60)
    expected['attempts'] += 1
    with pytest.raises(StageBlocked) as failure:
        StateStore.start_initial_repair(store, 'demo:issue-3', 'worker', 'plan_reviewer', expected,
            source_snapshot=store.delivery('demo:issue-3')['issue_snapshot'])
    assert failure.value.code == 'InitialRepairConflict'
    assert not store.delivery('demo:issue-3')['initial_repair']['receipts']


def test_large_feedback_blocks_without_discarding_findings(initial):
    delivery = initial[0]
    delivery[3].replies['plan_reviewer'] = 'finding ' * 30_000 + '\nVERDICT: REJECT'
    result = submit(delivery)
    assert result['error_code'] == 'InitialRepairHistoryTooLarge'
    assert result['initial_repair']['receipts'][0]['input']['output'] == delivery[3].replies['plan_reviewer']
    assert delivery[3].calls.count('planner') == 1


def test_diff_format_retry_preserves_checked_commit(initial):
    delivery = initial[0]
    agents = delivery[3]
    def review(_):
        agents.replies['diff_reviewer'] = ('unclear' if agents.calls.count('diff_reviewer') == 1
                                          else 'VERDICT: APPROVE')
    agents.hooks['diff_reviewer'] = review
    result = submit(delivery)
    assert result['status'] == 'dry-run'
    assert agents.calls.count('implementer') == 1
    assert agents.calls.count('diff_reviewer') == 2
    receipt = result['initial_repair']['receipts'][0]
    assert receipt['kind'] == 'format'
    assert receipt['input']['input_sha'] == result['checks']['sha'] == result['reviewed_sha']


def test_timeout_retains_diagnostics_without_repair_or_crash_takeover(initial):
    delivery, prompts, _ = initial
    delivery[0].projects['demo'].checks = ['echo timeout-evidence; sleep 10']
    delivery[0].projects['demo'].check_timeout = .1
    result = submit(delivery)
    assert result['error_code'] == 'WorkspaceDrainRequired'
    assert not result['initial_repair']['receipts']
    evidence = result['checks']['results'][0]
    assert evidence['stdout'] == 'timeout-evidence\n'
    assert 'timed out' in evidence['stderr']
    continued = reopen(initial)
    before = list(continued[3].calls)
    assert submit(continued)['error_code'] == 'WorkspaceDrainRequired'
    assert continued[3].calls == before


def test_expired_lease_cannot_write_timeout_or_reserve_repair(initial, monkeypatch):
    delivery = initial[0]
    delivery[0].projects['demo'].checks = ['sleep 10']
    delivery[0].projects['demo'].check_timeout = .1
    original = subprocess.Popen.communicate
    def expire(process, *args, **kwargs):
        try:
            return original(process, *args, **kwargs)
        except subprocess.TimeoutExpired:
            with delivery[1].db:
                delivery[1].db.execute('UPDATE leases SET expires=0')
            raise
    monkeypatch.setattr(subprocess.Popen, 'communicate', expire)
    with pytest.raises(StageBlocked) as failure:
        submit(delivery)
    assert failure.value.code == 'LeaseLost'
    result = delivery[1].delivery('demo:issue-3')
    assert result['checks']['status'] == 'running'
    assert not result['initial_repair']['receipts']
    assert delivery[3].calls.count('implementer') == 1


def test_fresh_discovery_cannot_reset_initial_source_or_budget(autofix):
    factory, _, scm, agents, base = autofix
    factory.p.initial_max_repairs = 5
    factory.policy.max_outstanding = 1
    _, number = ready(autofix, discover_one(autofix))
    factory.p.publication = 'dry-run'
    original = factory.c.submit('demo', number)
    assert original['status'] == 'dry-run'
    old_head = git(Path(original['workspace']), 'rev-parse', 'HEAD')
    (base / 'README').write_text('New base\n')
    git(base, 'commit', '-am', 'docs: advance base')
    factory.p.publication = 'enabled'
    assert factory.discover()['attempts'] == 1
    before = list(agents.calls)
    result = factory.c.tick('demo')
    assert result['error_code'] == 'InitialRepairConflict'
    assert result['initial_repair'] == original['initial_repair']
    assert result['base_sha'] == original['base_sha']
    assert git(Path(result['workspace']), 'rev-parse', 'HEAD') == old_head
    assert scm.pushes == scm.creates == 0
    assert agents.calls == before


@pytest.mark.parametrize('stage', ['plan_reviewer', 'diff_reviewer'])
@pytest.mark.parametrize('change,code', [('requirements', 'RequirementsChanged'),
    ('admission', 'IneligibleIssue'), ('read_failure', 'SCMAuthRequired')])
def test_source_change_during_review_preserves_evidence_and_budget(initial, stage, change, code):
    delivery = initial[0]
    _, store, scm, agents, _ = delivery
    def review(_):
        agents.replies[stage] = 'finding\nVERDICT: REJECT'
        if change == 'requirements':
            scm.issues[3] = replace(scm.issues[3], body='Changed requirements')
        elif change == 'admission':
            scm.issues[3] = replace(scm.issues[3], labels=())
        else:
            def unavailable(_):
                raise StageBlocked('fixture SCM read failure', 'SCMAuthRequired')
            scm.get_issue = unavailable
    agents.hooks[stage] = review
    result = submit(delivery)
    assert result['error_code'] == code
    assert result['initial_repair']['receipts'] == []
    author = 'planner' if stage == 'plan_reviewer' else 'implementer'
    rows = {r.stage: r for r in store.stages(result['job_id'])}
    assert rows[author].status == rows[stage].status == 'completed'
    assert rows[stage].output == 'finding\nVERDICT: REJECT'
    assert agents.calls.count(author) == agents.calls.count(stage) == 1
    assert store.contributing_models(result['job_id'], author)
    assert scm.pushes == scm.creates == 0


def test_source_snapshot_cas_precedes_budget_and_invalidation(initial, monkeypatch):
    delivery = initial[0]
    store, agents = delivery[1], delivery[3]
    agents.replies['plan_reviewer'] = 'finding\nVERDICT: REJECT'
    original = store.start_initial_repair
    def replace_snapshot(job_id, owner, *args, **kwargs):
        current = store.delivery(job_id)
        assert kwargs['source_snapshot'] == current['issue_snapshot']
        current['issue_snapshot'] = 'changed-after-remote-read'
        store.save_delivery(job_id, current, owner=owner)
        return original(job_id, owner, *args, **kwargs)
    monkeypatch.setattr(store, 'start_initial_repair', replace_snapshot)
    result = submit(delivery)
    assert result['error_code'] == 'RequirementsChanged'
    assert result['issue_snapshot'] == 'changed-after-remote-read'
    assert result['initial_repair']['receipts'] == []
    assert agents.calls == ['planner', 'plan_reviewer']
    rows = {r.stage: r for r in store.stages(result['job_id'])}
    assert rows['planner'].status == rows['plan_reviewer'].status == 'completed'


def test_legacy_acp_author_cannot_enter_initial_repair(initial, monkeypatch):
    saved_rejection(initial, monkeypatch)
    store = initial[0][1]
    with store.db:
        store.db.execute("UPDATE stages SET identity_version=0 WHERE job_id='demo:issue-3'")
        record = store.db.execute("SELECT rowid,detail FROM attempts WHERE job_id='demo:issue-3'"
            " AND stage='planner' AND outcome='completed'").fetchone()
        evidence = json.loads(record['detail'])
        evidence['executor'] = 'acp:planner'
        evidence['usage'].pop('model_identity_source', None)
        store.db.execute('UPDATE attempts SET detail=? WHERE rowid=?', (json.dumps(evidence), record['rowid']))
    continued = reopen(initial)
    before = list(continued[3].calls)
    saved = {r.stage: r for r in continued[1].stages('demo:issue-3')}
    with pytest.raises(StateReconciliationError, match='ModelIdentityMissing.*completed delivery stage'):
        submit(continued)
    assert continued[1].delivery('demo:issue-3')['initial_repair']['receipts'] == []
    assert None in continued[1].contributing_models('demo:issue-3', 'planner')
    current = {r.stage: r for r in continued[1].stages('demo:issue-3')}
    assert current['planner'].status == 'completed'
    assert current['planner'].output == saved['planner'].output
    assert current['planner'].evidence_id == saved['planner'].evidence_id
    assert continued[3].calls == before
