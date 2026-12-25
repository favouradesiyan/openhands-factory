"""Credential-free rejection provenance and bounded reviewer correction."""
import copy
import json

import pytest

from oh_factory.delivery import Delivery
from oh_factory.review_progress import findings, instructions, progress, validate
from test_initial_repair import initial, reopen
from test_delivery import delivery, submit


def receipt(key, sha, output='acceptance failure\nVERDICT: REJECT', kind='reject', report=None):
    return {'key': key, 'stage': 'plan_reviewer', 'kind': kind, 'phase': 'normal',
            'input': {'input_sha': sha, 'output': output, 'evidence_id': key}, 'progress': report}


def answer(policy, sha, *, status='addressed', verdict='APPROVE', blockers=None):
    report = {'dispositions': [{'id': item['id'], 'status': status,
                               'evidence': 'Acceptance check: current spec explicitly requires answer.txt = 42.'}
                              for item in findings(policy, 'plan_reviewer')],
              'new_blockers': blockers or [], 'suggestions': ['Optional naming preference']}
    return 'REVIEW_PROGRESS: ' + json.dumps(report) + '\nVERDICT: ' + verdict


def test_identical_and_alternating_artifact_need_reversal_for_every_occurrence():
    policy = {'receipts': [receipt('one', 'A'), receipt('two', 'B'), receipt('three', 'A')]}
    assert len(findings(policy)) == 3
    for sha in ('A', 'B'):
        with pytest.raises(ValueError, match='reversal'):
            validate(policy, 'plan_reviewer', sha, answer(policy, sha))
        report = validate(policy, 'plan_reviewer', sha, answer(policy, sha, status='reversed'))
        assert len(report['dispositions']) == 3
    assert validate(policy, 'plan_reviewer', 'C', answer(policy, 'C'))
    with pytest.raises(ValueError, match='JSON line'):
        validate(policy, 'plan_reviewer', 'C', 'VERDICT: APPROVE')


def test_structured_new_blockers_and_suggestions_have_distinct_roles():
    policy = {'receipts': [receipt('one', 'A')]}
    blockers = [{'finding': 'Missing timeout acceptance test', 'acceptance': 'Bounded shutdown',
                 'evidence': 'Spec lists no shutdown check', 'why_new': 'Newly added worker branch'}]
    report = validate(policy, 'plan_reviewer', 'B', answer(policy, 'B', verdict='REJECT', blockers=blockers))
    policy['receipts'].append(receipt('two', 'B', report=report))
    assert [item['id'] for item in findings(policy)] == ['one:0', 'two:0']
    assert findings(policy)[1]['finding'] == blockers[0]['finding']
    assert 'Optional naming' not in json.dumps(findings(policy))
    with pytest.raises(ValueError, match='approval cannot'):
        validate({'receipts': [receipt('one', 'A')]}, 'plan_reviewer', 'B',
                 answer({'receipts': [receipt('one', 'A')]}, 'B', blockers=blockers))


def test_format_receipt_is_not_a_new_finding_or_rejection_veto():
    policy = {'receipts': [receipt('format', 'A', kind='format')]}
    assert findings(policy) == []
    assert validate(policy, 'plan_reviewer', 'A', 'VERDICT: APPROVE') is None


def test_metrics_use_saved_reservations_not_provider_attempts():
    policy = {'limit': 5, 'receipts': [receipt(str(i), 'A', kind='format' if i == 4 else 'reject')
                                    for i in range(5)]}
    data = {'initial_repair': policy, 'reviewed_sha': 'done', 'provider_attempts': 100}
    summary = progress(data)
    assert (summary['normal_used'], summary['buffer_used'], summary['format_repairs']) == (3, 2, 1)
    assert summary['substantive_repairs'] == 4
    assert summary['first_pass'] is False and summary['within_three'] is False
    assert summary['repeated_findings'] == 3
    assert 'exact remaining failure' in instructions(data, 'planner')
    data['initial_repair']['receipts'] = []
    assert progress(data)['first_pass'] is True


def test_bare_reroll_cannot_approve_unchanged_plan(initial):
    delivery = initial[0]
    agents = delivery[3]
    agents.progress_contract = False
    def review(_):
        agents.replies['plan_reviewer'] = ('Unmet check\nVERDICT: REJECT'
                                         if agents.calls.count('plan_reviewer') == 1 else 'VERDICT: APPROVE')
    agents.hooks['plan_reviewer'] = review
    result = submit(delivery)
    assert result['error_code'] == 'InitialRepairBudgetExhausted'
    assert agents.calls.count('planner') == 2
    assert [r['kind'] for r in result['initial_repair']['receipts']] == ['reject'] + ['format'] * 4
    assert len(findings(result['initial_repair'])) == 1
    assert not result.get('reviewed_sha')


def test_corrected_report_retries_only_reviewer_and_survives_restart(initial, monkeypatch):
    delivery = initial[0]
    store, agents = delivery[1], delivery[3]
    agents.progress_contract = False
    def review(_):
        count = agents.calls.count('plan_reviewer')
        policy = store.delivery('demo:issue-3')['initial_repair']
        agents.replies['plan_reviewer'] = ('Unmet check\nVERDICT: REJECT' if count == 1 else
                                         'VERDICT: APPROVE' if count == 2 else
                                         answer(policy, 'unused', status='reversed'))
    agents.hooks['plan_reviewer'] = review
    original = store.start_initial_repair
    def crash(*args, **kwargs):
        result = original(*args, **kwargs)
        if len(result['initial_repair']['receipts']) == 2:
            raise KeyboardInterrupt
        return result
    monkeypatch.setattr(store, 'start_initial_repair', crash)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    before = copy.deepcopy(store.delivery('demo:issue-3')['initial_repair']['receipts'])
    continued = reopen(initial)
    store = continued[1]
    result = submit(continued)
    assert result['status'] == 'dry-run'
    assert result['initial_repair']['receipts'] == before
    assert agents.calls.count('planner') == 2
    assert agents.calls.count('plan_reviewer') == 3
    assert len(result['initial_repair']['reviews']) == 3  # rejection, corrected approval, diff approval
    assert progress(result)['within_three'] is True


def test_materially_revised_plan_requires_explicit_disposition(initial):
    delivery = initial[0]
    store, agents = delivery[1], delivery[3]
    agents.progress_contract = False
    agents.hooks['planner'] = lambda _: agents.replies.update(planner=f'Spec revision {agents.calls.count("planner")}')
    def review(_):
        policy = store.delivery('demo:issue-3')['initial_repair']
        agents.replies['plan_reviewer'] = ('Missing acceptance check\nVERDICT: REJECT' if not policy['receipts'] else
                                         answer(policy, 'unused'))
    agents.hooks['plan_reviewer'] = review
    result = submit(delivery)
    assert result['status'] == 'dry-run'
    assert progress(result)['findings'][0]['disposition']['status'] == 'addressed'


def test_progress_cannot_be_written_by_expired_owner(initial):
    delivery = initial[0]
    result = submit(delivery)
    store = delivery[1]
    row = next(row for row in store.stages(result['job_id']) if row.stage == 'plan_reviewer')
    expected = {key: getattr(row, key) for key in ('attempts', 'input_sha', 'evidence_id', 'output')}
    before = store.delivery(result['job_id'])
    with pytest.raises(Exception, match='ownership lost'):
        store.record_initial_review(result['job_id'], 'expired', 'plan_reviewer', expected)
    assert store.delivery(result['job_id']) == before


def test_unchanged_code_can_receive_explicit_reversal(initial):
    delivery = initial[0]
    store, agents = delivery[1], delivery[3]
    agents.progress_contract = False
    def review(_):
        policy = store.delivery('demo:issue-3')['initial_repair']
        if not policy['receipts']:
            output = 'Wrongly claimed answer was absent\nVERDICT: REJECT'
        else:
            report = {'dispositions': [{'id': item['id'], 'status': 'reversed',
                                       'evidence': 'Checked answer.txt at the same commit: 42 and its check passed.'}
                                      for item in findings(policy, 'diff_reviewer')],
                      'new_blockers': [], 'suggestions': []}
            output = 'REVIEW_PROGRESS: ' + json.dumps(report) + '\nVERDICT: APPROVE'
        agents.replies['diff_reviewer'] = output
    agents.hooks['diff_reviewer'] = review
    result = submit(delivery)
    assert result['status'] == 'dry-run'
    original = result['initial_repair']['receipts'][0]['input']['input_sha']
    assert result['reviewed_sha'] == original
    assert agents.calls.count('implementer') == 2


def test_duplicate_json_keys_cannot_hide_a_blocker():
    output = ('REVIEW_PROGRESS: {"dispositions": [], "new_blockers": [1], '
              '"new_blockers": [], "suggestions": []}\nVERDICT: APPROVE')
    with pytest.raises(ValueError, match='valid JSON'):
        validate({'receipts': []}, 'plan_reviewer', 'A', output)


def test_legacy_diff_content_identity_is_not_backfilled_or_treated_as_changed():
    old = receipt('legacy', 'old-commit')
    old['stage'] = 'diff_reviewer'
    policy = {'receipts': [old], 'diff_inputs': {'new-commit': {'base_sha': 'base', 'tree_sha': 'tree'}}}
    before = copy.deepcopy(policy)
    report = {'dispositions': [{'id': 'legacy:0', 'status': 'addressed', 'evidence': 'Changed commit SHA'}],
              'new_blockers': [], 'suggestions': []}
    text = 'REVIEW_PROGRESS: ' + json.dumps(report) + '\nVERDICT: APPROVE'
    with pytest.raises(ValueError, match='content identity unavailable'):
        validate(policy, 'diff_reviewer', 'new-commit', text)
    report['dispositions'][0].update(status='reversed', evidence='Inspected recorded original commit: rejection was erroneous.')
    assert validate(policy, 'diff_reviewer', 'new-commit',
                    'REVIEW_PROGRESS: ' + json.dumps(report) + '\nVERDICT: APPROVE')
    assert policy == before


@pytest.mark.parametrize('reversal', [False, True])
def test_alternating_real_commits_bind_review_to_fixed_base_tree(initial, reversal):
    from oh_factory.scm import git
    delivery = initial[0]
    store, agents = delivery[1], delivery[3]
    agents.progress_contract = False
    heads, trees = [], []
    def implement(workspace):
        index = agents.calls.count('implementer') - 1
        (workspace / 'variant.txt').write_text(['A', 'B', 'A'][min(index, 2)])
    def review(workspace):
        heads.append(git(workspace, 'rev-parse', 'HEAD'))
        trees.append(git(workspace, 'rev-parse', 'HEAD^{tree}'))
        policy = store.delivery('demo:issue-3')['initial_repair']
        if len(heads) == 1:
            output = 'Variant A misses an acceptance check\nVERDICT: REJECT'
        else:
            status = 'unresolved' if len(heads) == 2 else 'reversed' if reversal else 'addressed'
            report = {'dispositions': [{'id': item['id'], 'status': status,
                      'evidence': 'Checked the exact variant and acceptance fixture at this commit.'}
                      for item in findings(policy, 'diff_reviewer')], 'new_blockers': [], 'suggestions': []}
            output = ('REVIEW_PROGRESS: ' + json.dumps(report)
                      + ('\nVERDICT: REJECT' if len(heads) == 2 else '\nVERDICT: APPROVE'))
        agents.replies['diff_reviewer'] = output
    agents.hooks.update(implementer=implement, diff_reviewer=review)
    result = submit(delivery)
    assert len(set(heads[:3])) == 3
    assert trees[0] == trees[2] != trees[1]
    recorded = result['initial_repair']['receipts'][0]
    assert recorded['input']['input_sha'] == heads[0]
    assert recorded['content_identity'] == {'base_sha': result['base_sha'], 'tree_sha': trees[0]}
    assert agents.calls.count('implementer') == 3
    if reversal:
        assert result['status'] == 'dry-run'
        assert result['reviewed_sha'] == heads[2]
    else:
        assert result['error_code'] == 'InitialRepairBudgetExhausted'
        assert all(r['kind'] == 'format' for r in result['initial_repair']['receipts'][2:])
        assert not result.get('reviewed_sha')


@pytest.mark.parametrize('flaky', [False, True])
def test_unchanged_failed_check_cannot_reroll_or_consume_all_reservations(initial, tmp_path, flaky):
    import shlex
    import sys
    delivery = initial[0]
    cfg, store, scm, agents, coordinator = delivery
    marker = tmp_path / 'check-count.txt'
    code = ("from pathlib import Path; import sys; "
            f"p=Path({str(marker)!r}); n=int(p.read_text())+1 if p.exists() else 1; "
            "p.write_text(str(n)); assert Path('bad.txt').exists(); "
            f"sys.exit(0 if {flaky!r} and n>1 else 1)")
    cfg.projects['demo'].checks = [shlex.join([sys.executable, '-c', code])]
    agents.hooks['implementer'] = lambda workspace: (workspace / 'bad.txt').write_text('bad')
    result = submit(delivery)
    assert result['error_code'] == 'InitialRepairNoProgress'
    assert agents.calls.count('implementer') == 2
    assert marker.read_text() == '1'
    assert len(result['initial_repair']['receipts']) == 1
    assert result['initial_repair']['receipts'][0]['stage'] == 'checks'
    assert not result.get('reviewed_sha')
    calls = list(agents.calls)
    again = submit(delivery)
    assert again['error_code'] == 'InitialRepairNoProgress' and agents.calls == calls
    assert marker.read_text() == '1'
    assert again['initial_repair']['receipts'] == result['initial_repair']['receipts']


@pytest.mark.parametrize('tamper', ['disposition', 'content_identity'])
def test_publication_rechecks_rejected_content_and_captured_identity(initial, monkeypatch, tamper):
    from dataclasses import replace
    delivery = initial[0]
    store, scm, agents = delivery[1], delivery[2], delivery[3]
    delivery[0].projects['demo'].publication = 'enabled'
    agents.hooks['diff_reviewer'] = lambda _: agents.replies.update(
        diff_reviewer='Missing answer\nVERDICT: REJECT' if agents.calls.count('diff_reviewer') == 1
        else 'VERDICT: APPROVE')  # Fixture supplies explicit reversal on the second review.
    original = Delivery._gate
    seen = []

    def gate(self, data, workspace, sha, review, checks, lease):
        seen.append(sha)
        if tamper == 'disposition':
            review = replace(review, output=review.output.replace('"reversed"', '"addressed"'))
        else:
            # Both records agree, so only the content identity check can refuse.
            data['initial_repair']['diff_inputs'][sha]['tree_sha'] = 'different-tree'
            store.save_delivery(lease.job_id, data, owner=lease.owner)
        return original(self, data, workspace, sha, review, checks, lease)

    monkeypatch.setattr(Delivery, '_gate', gate)
    result = submit(delivery)
    assert seen
    assert result['error_code'] == ('PublicationBlocked' if tamper == 'disposition' else 'HeadMismatch')
    assert scm.pushes == scm.creates == 0
