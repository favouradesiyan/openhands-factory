"""Autofix handoff reuses saved-base discovery and exact repaired-commit evidence."""
import pytest

from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked
from oh_factory.feedback import Finding
from oh_factory.scm import git
from test_autofix import autofix
from test_autofix_recovery import legacy_proof, reopen
from test_autofix_repaired_commit import BROKEN, prepared
from test_delivery import delivery


@pytest.fixture
def handoff(autofix):
    f, _, scm, _, _ = autofix
    f.p.watchdog_statuses = True
    f.p.feedback.review_bots = {"qodo[bot]": 42}
    scm.status_calls = []
    scm.status_hook = None

    def publish_status(sha, context, state, description):
        scm.status_calls.append((sha, context, state, description))
        if scm.status_hook:
            scm.status_hook(context, state)
        return len(scm.status_calls)

    scm.publish_status = publish_status
    return autofix


def reviews(scm):
    return [(sha, state) for sha, context, state, _ in scm.status_calls if context.endswith('/review')]


def feedback(scm):
    scm.findings = [Finding(scm.draft.repo, scm.draft.number, scm.draft.sha, 'pr-agent',
                            'feedback-1', 'Document the return value.', 'qodo[bot]', 42, True)]


def test_success_restart_and_tick_reuse_discovery_and_repaired_proof(handoff):
    f, finding, number = prepared(handoff)
    _, sandbox, scm, agents, _ = handoff
    result = f.c.submit('demo', number)
    assert result['status'] == 'published', result
    assert len(scm.status_calls) == 2
    assert all(sha == result['reviewed_sha'] and state == 'success'
               for sha, _, state, _ in scm.status_calls)
    assert result['checks']['autofix_replay']['input']['evidence_id'] == finding['evidence']['evidence_id']
    counts = len(agents.calls), len(sandbox.calls), len(sandbox.probes)
    f = reopen(handoff)[0]
    assert f.c.submit('demo', number)['status'] == 'published'
    f.c.tick('demo')
    assert counts == (len(agents.calls), len(sandbox.calls), len(sandbox.probes))
    assert len(scm.status_calls) == 2 and scm.creates == scm.pushes == 1


@pytest.mark.parametrize('context', ['tests', 'review'])
def test_lost_reply_then_tick_retries_only_handoff(handoff, context):
    f, _, number = prepared(handoff)
    _, sandbox, scm, agents, _ = handoff
    def lose(name, state):
        if name.endswith('/' + context):
            raise StageBlocked('lost reply', 'WatchdogStatusFailed')
    scm.status_hook = lose
    result = f.c.submit('demo', number)
    assert result['error_code'] == 'WatchdogStatusFailed', result
    counts = len(agents.calls), len(sandbox.calls), len(sandbox.probes)
    scm.status_hook = None
    f = reopen(handoff)[0]
    f.c.tick('demo')
    saved = f.store.delivery(result['job_id'])
    assert saved['status'] == 'published', saved
    assert all(not saved['watchdog_statuses'][key].get('pending') for key in ('tests', 'review'))
    assert counts == (len(agents.calls), len(sandbox.calls), len(sandbox.probes))
    assert scm.creates == scm.pushes == 1 and not saved.get('repairs')


@pytest.mark.parametrize('mode', ['disabled', 'dry-run', 'broken'])
def test_no_success_without_opt_in_publication_and_fixed_defect(handoff, mode):
    f, _, number = prepared(handoff)
    _, sandbox, scm, _, _ = handoff
    if mode == 'disabled':
        f.p.watchdog_statuses = False
    elif mode == 'dry-run':
        f.p.publication = 'dry-run'
    else:
        sandbox.implementation = BROKEN
    result = f.c.submit('demo', number)
    assert result['status'] == {'disabled': 'published', 'dry-run': 'dry-run', 'broken': 'blocked'}[mode]
    assert not scm.status_calls


def test_advanced_base_does_not_block_feedback_withdrawal_or_repaired_statuses(handoff):
    f, _, number = prepared(handoff)
    _, sandbox, scm, _, base = handoff
    first = f.c.submit('demo', number)
    (base / 'README').write_text('Base advanced\n')
    git(base, 'commit', '-am', 'docs: advance base')
    feedback(scm)
    sandbox.implementation = 'def add(left, right):\n    """Return the sum."""\n    return left + right\n'
    result = f.c.tick('demo')
    assert result['status'] == 'published', result
    assert result['base_sha'] == first['base_sha']
    assert result['reviewed_sha'] != first['reviewed_sha']
    assert reviews(scm) == [(first['reviewed_sha'], 'success'), (first['reviewed_sha'], 'pending'),
                            (result['reviewed_sha'], 'success')]
    assert result['checks']['autofix_replay']['input']['sha'] == result['reviewed_sha']
    assert scm.creates == scm.updates == 1 and scm.pushes == 2


@pytest.mark.parametrize('change', ['evidence', 'source', 'paths', 'remote', 'lease'])
def test_admission_changes_between_status_writes_prevent_review(handoff, change):
    f, finding, number = prepared(handoff)
    scm = handoff[2]
    def mutate(context, state):
        if change == 'evidence':
            legacy_proof(f, finding['fingerprint'])
        elif change == 'source':
            # A newly refreshed finding is not proof for this delivery's saved base.
            saved = f.store.finding(finding['fingerprint'])
            saved['source_sha'] = 'a' * 40
            import json
            with f.store.db:
                f.store.db.execute('UPDATE autofix_findings SET data=? WHERE fingerprint=?',
                                   (json.dumps(saved), finding['fingerprint']))
        elif change == 'paths':
            f.policy.allowed_paths = ['other.py']
        elif change == 'remote':
            scm.remote = 'b' * 40
        else:
            with f.store.db:
                f.store.db.execute('UPDATE leases SET expires=0')
    scm.status_hook = mutate
    if change == 'lease':
        with pytest.raises(StageBlocked, match='lease'):
            f.c.submit('demo', number)
    else:
        result = f.c.submit('demo', number)
        assert result['status'] == 'blocked', result
    assert len(scm.status_calls) == 1 and not reviews(scm)


def test_corrupted_repaired_receipt_cannot_attest_even_after_draft_write(handoff, monkeypatch):
    f, _, number = prepared(handoff)
    original = Delivery._watchdog_statuses
    def corrupt(self, job_id, issue, data, lease):
        data['checks']['autofix_replay']['input']['sha'] = 'a' * 40
        self.store.save_delivery(job_id, data, owner=lease.owner)
        return original(self, job_id, issue, data, lease)
    monkeypatch.setattr(Delivery, '_watchdog_statuses', corrupt)
    result = f.c.submit('demo', number)
    assert result['error_code'] == 'RepairedVerificationRequired', result
    assert not handoff[2].status_calls


@pytest.mark.parametrize('uncertain', [False, True])
def test_legacy_withdraws_prior_success_and_never_reapproves_without_proof(handoff, uncertain):
    f, finding, number = prepared(handoff)
    _, sandbox, scm, agents, _ = handoff
    if uncertain:
        def lose(context, state):
            if context.endswith('/review'):
                raise StageBlocked('lost success reply', 'WatchdogStatusFailed')
        scm.status_hook = lose
    first = f.c.submit('demo', number)
    assert first['status'] == ('blocked' if uncertain else 'published')
    counts = len(agents.calls), len(sandbox.calls), len(sandbox.probes)
    legacy_proof(f, finding['fingerprint'])
    scm.status_hook = None
    feedback(scm)
    f = reopen(handoff)[0]
    result = f.c.submit('demo', number)
    assert result['error_code'] == 'VerificationRequired', result
    assert reviews(scm) == [(first['reviewed_sha'], 'success'), (first['reviewed_sha'], 'pending')]
    f.c.tick('demo')
    assert len(reviews(scm)) == 2
    assert counts == (len(agents.calls), len(sandbox.calls), len(sandbox.probes))
    assert not result.get('repairs') and scm.creates == scm.pushes == 1


@pytest.mark.parametrize('failure', ['lost-reply', 'save-before', 'save-after'])
def test_legacy_withdrawal_uncertainty_recovers_after_restart(handoff, monkeypatch, failure):
    f, finding, number = prepared(handoff)
    scm = handoff[2]
    first = f.c.submit('demo', number)
    legacy_proof(f, finding['fingerprint'])
    if failure == 'lost-reply':
        scm.status_hook = lambda *a: (_ for _ in ()).throw(StageBlocked('lost reply', 'WatchdogStatusFailed'))
    else:
        save = f.store.save_delivery
        tripped = False
        def uncertain(job_id, data, **kwargs):
            nonlocal tripped
            receipt = data.get('watchdog_statuses', {}).get('review', {})
            if not tripped and receipt.get('state') == 'pending' and not receipt.get('pending'):
                tripped = True
                if failure == 'save-after':
                    save(job_id, data, **kwargs)
                raise RuntimeError('lost save acknowledgement')
            return save(job_id, data, **kwargs)
        monkeypatch.setattr(f.store, 'save_delivery', uncertain)
    assert f.c.submit('demo', number)['error_code'] == 'WatchdogStatusFailed'
    scm.status_hook = None
    f = reopen(handoff)[0]
    f.c.tick('demo')
    saved = f.store.delivery(first['job_id'])
    assert saved['error_code'] == 'VerificationRequired', saved
    assert saved['watchdog_statuses']['review']['state'] == 'pending'
    assert not saved['watchdog_statuses']['review'].get('pending')
    assert all(state == 'pending' for _, state in reviews(scm)[1:])
    assert scm.creates == scm.pushes == 1


def test_legacy_without_previous_handoff_never_writes_status(handoff):
    f, finding, number = prepared(handoff)
    f.p.watchdog_statuses = False
    assert f.c.submit('demo', number)['status'] == 'published'
    legacy_proof(f, finding['fingerprint'])
    f.p.watchdog_statuses = True
    assert f.c.submit('demo', number)['error_code'] == 'VerificationRequired'
    assert not handoff[2].status_calls


def test_reacquired_discovery_replays_before_restoring_success(handoff):
    f, finding, number = prepared(handoff)
    _, sandbox, scm, agents, _ = handoff
    first = f.c.submit('demo', number)
    legacy_proof(f, finding['fingerprint'])
    assert f.c.submit('demo', number)['error_code'] == 'VerificationRequired'
    old_replay = first['checks']['autofix_replay']['input']['evidence_id']
    author_calls = agents.calls.count('implementer')
    assert f.discover()['attempts'] == 1
    probe_count = len(sandbox.probes)
    f = reopen(handoff)[0]
    result = f.c.submit('demo', number)
    assert result['status'] == 'published', result
    assert result['checks']['autofix_replay']['input']['evidence_id'] != old_replay
    assert len(sandbox.probes) == probe_count + 1
    assert reviews(scm) == [(first['reviewed_sha'], state) for state in ('success', 'pending', 'success')]
    assert agents.calls.count('implementer') == author_calls and scm.pushes == scm.creates == 1


@pytest.mark.parametrize('boundary', ['lease', 'remote'])
def test_legacy_withdrawal_rechecks_owner_after_feedback_read(handoff, boundary):
    f, finding, number = prepared(handoff)
    scm = handoff[2]
    f.c.submit('demo', number)
    legacy_proof(f, finding['fingerprint'])
    original = scm.feedback
    def changed(*args):
        snapshot = original(*args)
        if boundary == 'lease':
            with f.store.db:
                f.store.db.execute('UPDATE leases SET expires=0')
        else:
            scm.remote = 'b' * 40
        return snapshot
    scm.feedback = changed
    if boundary == 'lease':
        with pytest.raises(StageBlocked, match='lease'):
            f.c.submit('demo', number)
    else:
        assert f.c.submit('demo', number)['error_code'] == 'HeadMismatch'
    assert len(scm.status_calls) == 2


@pytest.mark.parametrize('mode', ['disabled', 'dry-run'])
def test_legacy_withdrawal_respects_both_opt_ins(handoff, mode):
    f, finding, number = prepared(handoff)
    scm = handoff[2]
    f.c.submit('demo', number)
    legacy_proof(f, finding['fingerprint'])
    if mode == 'disabled':
        f.p.watchdog_statuses = False
    else:
        f.p.publication = 'dry-run'
    f.c.submit('demo', number)
    assert len(scm.status_calls) == 2


@pytest.mark.parametrize('failure', ['IsolationUnavailable', 'interrupt'])
def test_replay_refresh_withdraws_before_failure_and_restart(handoff, monkeypatch, failure):
    f, finding, number = prepared(handoff)
    _, sandbox, scm, agents, _ = handoff
    first = f.c.submit('demo', number)
    legacy_proof(f, finding['fingerprint'])
    # Discovery can refresh proof before Delivery has observed the legacy record.
    assert f.discover()['attempts'] == 1
    feedback(scm)
    calls = list(agents.calls)
    def fail(*args, **kwargs):
        assert reviews(scm)[-1] == (first['reviewed_sha'], 'pending')
        if failure == 'interrupt':
            raise KeyboardInterrupt
        raise StageBlocked('fixture sandbox unavailable', failure)
    with monkeypatch.context() as patch:
        patch.setattr(sandbox, 'reproduce', fail)
        if failure == 'interrupt':
            with pytest.raises(KeyboardInterrupt):
                f.c.submit('demo', number)
        else:
            assert f.c.submit('demo', number)['error_code'] == failure
    assert agents.calls == calls
    assert reviews(scm) == [(first['reviewed_sha'], state) for state in ('success', 'pending')]
    f = reopen(handoff)[0]
    agents.replies['diff_reviewer'] = 'VERDICT: REJECT'  # Dismiss the external finding.
    result = f.c.submit('demo', number)
    assert result['status'] == 'published', result
    # A blocked replay first restores the artifact; the next normal tick settles feedback.
    f.c.tick('demo')
    result = f.store.delivery(first['job_id'])
    assert reviews(scm)[-1] == (first['reviewed_sha'], 'success')
    assert not result.get('repairs') and scm.creates == scm.pushes == 1
