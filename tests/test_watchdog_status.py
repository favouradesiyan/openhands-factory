"""Exact-commit watchdog attestations, using real Git/SQLite and fake providers."""
from dataclasses import replace
from pathlib import Path

import pytest

from oh_factory.config import FactoryConfig
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.state import StateStore
from test_delivery import delivery, submit, enable, new_head
from test_feedback import finding, repair
from test_scm import github


@pytest.fixture
def handoff(delivery):
    cfg, store, scm, agents, c = delivery
    cfg.projects['demo'].watchdog_statuses = True
    cfg.projects['demo'].feedback.review_bots = {'qodo[bot]': 42}
    enable(delivery)
    scm.status_calls = []
    scm.status_hook = None

    def publish_status(sha, context, state, description):
        scm.status_calls.append((sha, context, state, description))
        if scm.status_hook:
            scm.status_hook(context, state)
        return len(scm.status_calls)

    scm.publish_status = publish_status
    return delivery


def reopen(handoff):
    cfg, store, scm, agents, c = handoff
    store.close()
    store = StateStore(cfg.state_db)
    return cfg, store, scm, agents, Coordinator(cfg, store, agents.factory, skip_preflight=True)


def review_states(scm):
    return [call[2] for call in scm.status_calls if call[1] == 'software-factory/review']


def test_success_and_restart_deduplicate_without_replaying_agents(handoff):
    result = submit(handoff)
    assert result['status'] == 'published', result
    scm, agents = handoff[2:4]
    assert len(scm.status_calls) == 2
    assert all(call[0] == scm.remote and call[2] == 'success' for call in scm.status_calls)
    assert len(scm.status_calls[0][3]) == 81
    calls = list(agents.calls)
    handoff = reopen(handoff)
    assert submit(handoff)['status'] == 'published'
    handoff[-1].tick('demo', scm)
    assert agents.calls == calls
    assert len(scm.status_calls) == 2 and scm.creates == 1 and scm.updates == 0


@pytest.mark.parametrize('mode', ['disabled', 'dry-run'])
def test_no_status_writes_without_both_opt_ins(handoff, mode):
    p = handoff[0].projects['demo']
    if mode == 'disabled':
        p.watchdog_statuses = False
    else:
        p.publication = 'dry-run'
    submit(handoff)
    assert not handoff[2].status_calls


@pytest.mark.parametrize('failure', ['lost-reply', 'interrupt'])
def test_partial_write_restarts_handoff_without_republishing(handoff, failure):
    scm, agents = handoff[2:4]
    def fail(context, state):
        if context.endswith('/review'):
            if failure == 'interrupt':
                raise KeyboardInterrupt
            raise StageBlocked('unconfirmed status', 'WatchdogStatusFailed')
    scm.status_hook = fail
    if failure == 'interrupt':
        with pytest.raises(KeyboardInterrupt):
            submit(handoff)
    else:
        assert submit(handoff)['error_code'] == 'WatchdogStatusFailed'
    saved = handoff[1].delivery('demo:issue-3')
    assert saved['watchdog_statuses']['review']['pending'] is True
    calls = list(agents.calls)
    scm.status_hook = None
    handoff = reopen(handoff)
    handoff[-1].tick('demo', scm)
    assert handoff[1].delivery('demo:issue-3')['status'] == 'published'
    assert agents.calls == calls and scm.updates == 0 and scm.creates == 1
    assert len([c for c in scm.status_calls if c[1].endswith('/tests')]) == 1
    assert len(review_states(scm)) == 2


def test_lost_pending_ack_then_ignored_feedback_restores_success(handoff):
    submit(handoff)
    scm, agents = handoff[2:4]
    scm.findings = [finding(handoff)]
    def lost_pending(context, state):
        if state == 'pending':
            raise StageBlocked('lost response', 'WatchdogStatusFailed')
    scm.status_hook = lost_pending
    assert submit(handoff)['error_code'] == 'WatchdogStatusFailed'
    assert review_states(scm) == ['success', 'pending']
    scm.status_hook = None
    agents.replies['diff_reviewer'] = 'VERDICT: REJECT'
    handoff = reopen(handoff)
    result = submit(handoff)
    assert result['status'] == 'published', result
    assert review_states(scm) == ['success', 'pending', 'pending', 'success']
    assert scm.creates == 1 and scm.updates == 0


def test_partial_initial_handoff_with_new_feedback_does_not_restore_success(handoff):
    scm, agents = handoff[2:4]
    scm.status_hook = lambda context, state: (_ for _ in ()).throw(
        StageBlocked('unconfirmed', 'WatchdogStatusFailed')) if context.endswith('/review') else None
    assert submit(handoff)['error_code'] == 'WatchdogStatusFailed'
    scm.status_calls.clear()
    scm.status_hook = None
    scm.findings = [finding(handoff)]
    agents.replies['diff_reviewer'] = 'VERDICT: REJECT'
    def during_verification(ws):
        assert review_states(scm) == ['pending']
    agents.hooks['diff_reviewer'] = during_verification
    assert submit(reopen(handoff))['status'] == 'published'
    assert review_states(scm) == ['pending', 'success']


def test_multiple_findings_keep_review_pending_until_all_dismissed(handoff):
    submit(handoff)
    scm, agents = handoff[2:4]
    first = finding(handoff)
    scm.findings = [first, replace(first, id='signal-2')]
    agents.replies['diff_reviewer'] = 'VERDICT: REJECT'
    assert submit(handoff)['status'] == 'published'
    assert review_states(scm) == ['success', 'pending']
    assert submit(handoff)['status'] == 'published'
    assert review_states(scm) == ['success', 'pending', 'success']


def test_confirmed_exhausted_feedback_never_restores_success(handoff):
    submit(handoff)
    handoff[0].projects['demo'].feedback.max_repairs = 0
    scm = handoff[2]
    scm.findings = [finding(handoff)]
    result = submit(handoff)
    assert result['error_code'] == 'RepairBudgetExhausted'
    assert review_states(scm) == ['success', 'pending']
    assert submit(handoff)['error_code'] == 'RepairBudgetExhausted'
    assert review_states(scm) == ['success', 'pending']


def test_repaired_commit_gets_fresh_statuses(handoff):
    original = submit(handoff)['reviewed_sha']
    scm = handoff[2]
    scm.findings = [finding(handoff)]
    repair(handoff)
    result = submit(handoff)
    assert result['status'] == 'published', result
    assert result['reviewed_sha'] != original
    assert [(c[0], c[2]) for c in scm.status_calls if c[1].endswith('/review')] == [
        (original, 'success'), (original, 'pending'), (result['reviewed_sha'], 'success')]


@pytest.mark.parametrize('change', ['head', 'dirty', 'checks', 'requirements', 'identity'])
def test_existing_evidence_changes_prevent_new_statuses(handoff, change):
    result = submit(handoff)
    scm = handoff[2]
    saved = handoff[1].delivery('demo:issue-3')
    saved.pop('watchdog_statuses')
    handoff[1].save_delivery('demo:issue-3', saved)
    scm.status_calls.clear()
    if change == 'head':
        scm.remote = 'a' * 40
    elif change == 'dirty':
        (Path(result['workspace']) / 'extra').write_text('dirty')
    elif change == 'checks':
        handoff[0].projects['demo'].checks = ['true']
    elif change == 'requirements':
        scm.issues[3] = replace(scm.issues[3], body='changed')
    else:
        handoff[1].db.execute("UPDATE stages SET models='[\"implementation-model\"]' WHERE role='diff_reviewer'")
        handoff[1].db.commit()
    assert submit(handoff)['status'] == 'blocked'
    assert not scm.status_calls


def test_remote_moves_between_status_writes(handoff):
    scm = handoff[2]
    def move(context, state):
        scm.remote = 'b' * 40
    scm.status_hook = move
    result = submit(handoff)
    assert result['error_code'] == 'HeadMismatch'
    assert len(scm.status_calls) == 1
    assert result['watchdog_statuses']['tests']['pending']


def test_autofix_handoff_is_explicitly_excluded(handoff):
    from oh_factory.delivery import Delivery
    helper = Delivery(handoff[-1], 'demo', handoff[2])
    helper._watchdog_statuses('demo:issue-3', handoff[2].issues[3], {'autofix_fingerprint': 'finding'}, None)
    assert not handoff[2].status_calls


def test_gitlab_cannot_enable_github_handoff(handoff):
    cfg = handoff[0].model_dump()
    cfg['projects']['demo']['scm'] = 'gitlab'
    with pytest.raises(ValueError, match='watchdog_statuses requires GitHub'):
        FactoryConfig.model_validate(cfg)


def test_status_transport_uses_pinned_helper_and_fixed_sha(github, monkeypatch):
    from oh_factory.scm import github_client
    def request(token, method, path, **kwargs):
        assert token == 'sentinel' and method == 'POST'
        assert path == '/repos/owner/repo/statuses/' + 'a' * 40
        assert kwargs == {'body': {'context': 'software-factory/tests', 'state': 'success',
                                  'description': 'Factory evidence ' + 'b' * 64}, 'expected_status': 201}
        return {**kwargs['body'], 'id': 42}, {}
    monkeypatch.setattr(github_client, 'github_request', request)
    assert github.publish_status('a' * 40, 'software-factory/tests', 'success', 'Factory evidence ' + 'b' * 64) == 42


@pytest.mark.parametrize('response', [{}, {'id': True}, {'id': 0}, {'id': 1, 'state': 'pending'}, None])
def test_status_malformed_response_is_retryable(github, monkeypatch, response):
    from oh_factory.scm import github_client
    monkeypatch.setattr(github_client, 'github_request', lambda *a, **kw: (response, {}))
    with pytest.raises(StageBlocked) as error:
        github.publish_status('a' * 40, 'software-factory/tests', 'success', 'Factory evidence ' + 'b' * 64)
    assert error.value.code == 'WatchdogStatusFailed'


def test_status_error_is_sanitized(github, monkeypatch):
    from oh_factory.scm import github_client
    def fail(*a, **kw):
        raise OSError('sentinel')
    monkeypatch.setattr(github_client, 'github_request', fail)
    with pytest.raises(StageBlocked) as error:
        github.publish_status('a' * 40, 'software-factory/review', 'pending', 'Factory evidence ' + 'b' * 64)
    assert 'sentinel' not in str(error.value)
    assert error.value.code == 'WatchdogStatusFailed'


def test_new_finding_between_status_posts_withdraws_review(handoff):
    scm = handoff[2]
    def finding_after_tests(context, state):
        if context.endswith('/tests'):
            scm.findings = [finding(handoff)]
    scm.status_hook = finding_after_tests
    assert submit(handoff)['status'] == 'published'
    assert review_states(scm) == ['pending']


def test_revoked_admission_between_posts_prevents_review(handoff):
    scm = handoff[2]
    def revoke(context, state):
        scm.issues[3] = replace(scm.issues[3], labels=())
    scm.status_hook = revoke
    assert submit(handoff)['error_code'] == 'IneligibleIssue'
    assert len(scm.status_calls) == 1


def test_lost_lease_before_handoff_never_writes(handoff):
    scm, store = handoff[2], handoff[1]
    publish = scm.publish
    def expire(*args):
        draft = publish(*args)
        store.db.execute('UPDATE leases SET expires=0')
        store.db.commit()
        return draft
    scm.publish = expire
    with pytest.raises(StageBlocked) as error:
        submit(handoff)
    assert error.value.code == 'LeaseLost'
    assert not scm.status_calls


@pytest.mark.parametrize('sha,context,state,description', [
    ('main', 'software-factory/tests', 'success', 'Factory evidence ' + 'b' * 64),
    ('a' * 40, 'foreign/context', 'success', 'Factory evidence ' + 'b' * 64),
    ('a' * 40, 'software-factory/tests', 'failure', 'Factory evidence ' + 'b' * 64),
    ('a' * 40, 'software-factory/tests', 'success', 'secret task text'),
])
def test_invalid_status_input_never_calls_transport(github, monkeypatch, sha, context, state, description):
    from oh_factory.scm import github_client
    monkeypatch.setattr(github_client, 'github_request', lambda *a, **kw: pytest.fail('unexpected write'))
    with pytest.raises(StageBlocked):
        github.publish_status(sha, context, state, description)


@pytest.mark.parametrize('commit', [True, False])
@pytest.mark.parametrize('context,pending', [('tests', True), ('tests', False), ('review', True), ('review', False)])
def test_uncertain_receipt_save_recovers_without_agent_or_pr_replay(handoff, monkeypatch, commit, context, pending):
    store, scm, agents = handoff[1:4]
    save = store.save_delivery
    tripped = False
    def interrupted(job_id, data, **kwargs):
        nonlocal tripped
        receipt = data.get('watchdog_statuses', {}).get(context, {})
        hit = not tripped and receipt and bool(receipt.get('pending')) == pending
        if hit:
            tripped = True
            if commit:
                save(job_id, data, **kwargs)
            raise RuntimeError('lost save acknowledgement')
        return save(job_id, data, **kwargs)
    monkeypatch.setattr(store, 'save_delivery', interrupted)
    result = submit(handoff)
    assert result['error_code'] == 'WatchdogStatusFailed', result
    calls = list(agents.calls)
    handoff = reopen(handoff)
    handoff[-1].tick('demo', scm)
    assert handoff[1].delivery('demo:issue-3')['status'] == 'published'
    assert agents.calls == calls
    assert scm.creates == 1 and scm.updates == 0
    assert all(not handoff[1].delivery('demo:issue-3')['watchdog_statuses'][n].get('pending')
               for n in ('tests', 'review'))


@pytest.mark.parametrize('target', ['https://api.github.com/same', 'https://other.example/'])
def test_status_transport_refuses_all_write_redirects(github, monkeypatch, target):
    import io
    import urllib.request
    from email.message import Message
    from urllib.response import addinfourl
    seen = []
    def response(handler, req):
        seen.append(req.full_url)
        headers = Message()
        headers['Location'] = target
        result = addinfourl(io.BytesIO(b''), headers, req.full_url, 307)
        result.msg = 'Temporary Redirect'
        return result
    monkeypatch.setattr(urllib.request.HTTPSHandler, 'https_open', response)
    with pytest.raises(StageBlocked) as error:
        github.publish_status('a' * 40, 'software-factory/tests', 'success', 'Factory evidence ' + 'b' * 64)
    assert error.value.code == 'WatchdogStatusFailed'
    assert len(seen) == 1
