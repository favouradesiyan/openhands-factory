from dataclasses import replace
from pathlib import Path
import pytest

from oh_factory import autofix as af
from oh_factory.errors import StageBlocked
from test_autofix import autofix, discover_one, ready
from test_delivery import delivery
from test_gitlab import API, gitlab, issue_json, verified_checkout
from test_autofix_recovery import advance_fixture_base, legacy_proof, reopen, reviewed_auth_failure

@pytest.fixture
def bound(autofix,monkeypatch):
    factory, sandbox, scm, agents, base = autofix
    factory.p.scm, factory.p.gitlab_api_url = "gitlab", API
    scm.canonical_repo = API + "/projects/42"
    scm.repo_aliases = {factory.p.repo, scm.canonical_repo}
    monkeypatch.setattr(scm, "checkout", verified_checkout(scm, scm.checkout))
    return (af.AutofixFactory(factory.c,"demo",sandbox), sandbox, scm, agents, base)

def test_before_staging(bound,monkeypatch):
    f, _, scm, _, base = bound
    _, blocked = reviewed_auth_failure(bound, monkeypatch)
    advance_fixture_base(base)
    assert f.discover()["attempts"] == 1
    original = f.store.delivery(blocked["job_id"])
    call = scm.checkout
    def stop(*args):
        call(*args)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(scm,"checkout",stop)
        with pytest.raises(KeyboardInterrupt):
            f.c.tick("demo")
    f = reopen(bound)[0]
    data = f.store.delivery(blocked['job_id'])
    assert data["restart_checkout_sha"] == blocked["reviewed_sha"]
    assert data["restart_source"] == {"base_sha": original["base_sha"],
                                       "checkout_source": original["checkout_source"]}
    result = f.c.submit("demo",int(blocked['job_id'].rsplit('-',1)[1]))
    assert result["status"] == "published", result
    assert result["checkout_source"]["sha"] == result["base_sha"]
    assert scm.pushes == scm.creates == 1

@pytest.mark.parametrize("method",["find_issue","create_issue"])
def test_bad_tracker_owner(gitlab,monkeypatch,method):
    marker = '<!-- oh-factory finding: fixture -->'
    result = issue_json(project_id=82,iid=9,description=marker)
    def call(path,*args,**kwargs):
        assert path == "/projects/42/issues"
        return [result] if method == "find_issue" else result
    monkeypatch.setattr(gitlab,"_api",call)
    with pytest.raises(StageBlocked) as error:
        gitlab.find_issue(marker) if method == "find_issue" else gitlab.create_issue("Title",marker)
    assert error.value.code == "SourceMismatch"

def test_pinned_missing_receipt(bound):
    f, sandbox, scm, _, base = bound
    finding, number = ready(bound,discover_one(bound))
    draft = f.c.submit("demo",number)
    assert draft["status"] == "published"
    data = f.store.delivery(draft["job_id"])
    del data["checkout_source"]
    f.store.save_delivery(draft["job_id"],data)
    legacy_proof(f,finding["fingerprint"])
    advance_fixture_base(base)
    f = reopen(bound)[0]
    assert not f._complete(f.store.finding(finding['fingerprint']))
    scan = f.discover()
    assert not scan.get("pinned")
    assert not f._complete(f.store.finding(finding['fingerprint']))
    assert "checkout_source" not in f.store.delivery(draft["job_id"])

@pytest.mark.parametrize("changed", ["repo", "base"])
def test_finding_wrong_project(bound, monkeypatch, changed):
    f, _, scm, _, base = bound
    finding, number = ready(bound,discover_one(bound))
    assert finding['repo'].endswith('/42')
    f = reopen(bound)[0]
    # Same configured namespace now resolves to another numeric project, which has this closed IID.
    if changed == "repo":
        scm.canonical_repo = API + "/projects/82"
        scm.repo_aliases = {f.p.repo, scm.canonical_repo}
    else:
        from oh_factory.scm import git
        git(base, "branch", "other-base")
        f.p.base_branch = "other-base"
    scm.issues[number] = replace(scm.issues[number],open=False)
    before = f.store.finding(finding["fingerprint"])
    monkeypatch.setattr(scm, "get_issue", lambda *a: pytest.fail("foreign source must not query tracker"))
    f.discover()
    saved = f.store.finding(finding['fingerprint'])
    assert saved == before

def test_enable_while_install_pending(delivery, monkeypatch):
    cfg, store, scm, agents, c = delivery
    p = cfg.projects['demo']
    p.scm, p.gitlab_api_url, p.publication = "gitlab",API,"dry-run"
    scm.canonical_repo = API + "/projects/42"
    scm.repo_aliases = {p.repo, scm.canonical_repo}
    rename = Path.rename
    def before_install(source,target):
        if "-checkout-" in source.name:
            raise KeyboardInterrupt
        return rename(source,target)
    with monkeypatch.context() as m:
        m.setattr(Path,"rename",before_install)
        with pytest.raises(KeyboardInterrupt):
            c.submit("demo",3,scm)
    checkpoint = store.delivery("demo:issue-3")
    assert checkpoint["checkout_install"] and not checkpoint.get("base_sha") and agents.calls == []
    p.publication = "enabled"
    from oh_factory.state import StateStore
    store.close()
    c.store = StateStore(cfg.state_db)
    seen = []
    def denied():
        seen.append(list(agents.calls))
        raise StageBlocked("fixture admission denied","GitLabPublicationUnverified")
    monkeypatch.setattr(scm,"require_safe_publication",denied)
    monkeypatch.setattr(scm,"push",lambda *a: denied())
    with pytest.raises(StageBlocked) as error:
        c.submit("demo",3,scm)
    assert error.value.code == "GitLabPublicationUnverified"
    assert seen == [[]]
    assert not c.store.delivery("demo:issue-3").get("base_sha")

