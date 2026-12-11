from pathlib import Path
import pytest
from oh_factory.errors import StageBlocked
from oh_factory.scm import git
from oh_factory.state import StateStore
from test_delivery import delivery
from test_autofix import autofix, discover_one, VERIFICATION
from test_gitlab import API
from test_gitlab_recovery_boundaries import bound

def test_reopen_after_checkout_receipt_commit(delivery, monkeypatch):
    cfg, store, scm, agents, c = delivery
    p = cfg.projects['demo']
    p.scm, p.gitlab_api_url, p.publication = 'gitlab', API, 'dry-run'
    scm.canonical_repo = API + '/projects/42'
    scm.repo_aliases = {p.repo, scm.canonical_repo}
    original = store.save_delivery
    def interrupt(job, data, **options):
        original(job, data, **options)
        if data.get('base_sha'):
            raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(store, 'save_delivery', interrupt)
        with pytest.raises(KeyboardInterrupt):
            c.submit('demo', 3, scm)
    record = store.delivery('demo:issue-3')
    assert record['base_sha'] == record['checkout_source']['sha']
    assert 'checkout_install' not in record and agents.calls == []
    store.close()
    c.store = StateStore(cfg.state_db)
    p.publication = 'enabled'
    introspections = []
    def deny():
        introspections.append(list(agents.calls))
        raise StageBlocked('fixture denial', 'GitLabPublicationUnverified')
    monkeypatch.setattr(scm, 'require_safe_publication', deny)
    monkeypatch.setattr(scm, 'push', lambda *args: scm.require_safe_publication())
    result = c.submit('demo', 3, scm)
    assert result['error_code'] == 'GitLabPublicationUnverified'
    assert introspections == [[]], introspections

def test_unpromoted_rejection_after_base_change(bound, monkeypatch):
    f, sandbox, scm, _, base = bound
    f.policy.max_outstanding = 1
    sandbox.verification = {**VERIFICATION, 'expected_stdout': '5\n'}
    old = discover_one(bound)
    assert old['status'] == 'rejected' and not old.get('issue_number') and not old.get('promotion_intent')
    git(base, 'branch', 'next')
    head = scm.remote_head('main')
    remote_head = scm.remote_head
    monkeypatch.setattr(scm, 'remote_head', lambda branch: head if branch == 'next' else remote_head(branch))
    f.p.base_branch = 'next'
    sandbox.verification = VERIFICATION
    monkeypatch.setattr(scm, 'get_issue', lambda *args: pytest.fail('unexpected old issue lookup'))
    results = [f.discover()['status'] for _ in range(2)]
    assert results[0] == 'completed', results

@pytest.mark.parametrize("changed", ["base", "repo"])
@pytest.mark.parametrize("snapshot_saved", [False, True])
def test_saved_refresh_rechecks_base_before_verification(bound, monkeypatch, changed, snapshot_saved):
    from test_autofix import ready
    from test_autofix_recovery import advance_fixture_base, reopen
    f, sandbox, scm, _, base = bound
    git(base, 'branch', '-M', 'main')
    original, _ = ready(bound, discover_one(bound))
    advance_fixture_base(base)
    snapshot = f._snapshot
    def interrupt(scan, lease):
        if snapshot_saved:
            snapshot(scan, lease)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(f, '_snapshot', interrupt)
        with pytest.raises(KeyboardInterrupt):
            f.discover()
    pending = f.store.autofix_scan('demo')
    assert pending["refresh"] == [original["fingerprint"]]
    assert bool(pending.get("source")) == snapshot_saved
    before = f.store.finding(original["fingerprint"])
    git(base, 'switch', '-c', 'next')
    (base / 'README').write_text('only on the next branch\n')
    git(base, 'commit', '-am', 'test: distinguish replacement base')
    next_sha = git(base, 'rev-parse', 'next')
    assert next_sha != git(base, 'rev-parse', 'main')
    f = reopen(bound)[0]
    if changed == 'base':
        f.p.base_branch = 'next'
    else:
        scm.canonical_repo = API + '/projects/82'
        scm.repo_aliases = {f.p.repo, scm.canonical_repo}
    monkeypatch.setattr(scm, 'remote_head', lambda branch: git(base, 'rev-parse', 'refs/heads/' + branch))
    scan = f.discover()
    refreshed = f.store.finding(original['fingerprint'])
    assert scan["status"] == "blocked" and scan["error_code"] == "SourceMismatch"
    assert refreshed == before
