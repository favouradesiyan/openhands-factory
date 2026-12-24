"""Immutable REST destination and explicit Git publication safety boundary."""

import io
import json
import urllib.request
import urllib.response
from email.message import Message

import pytest

from oh_factory._vendor import gitlab as upstream
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.gitlab import GitLab
from oh_factory.state import StateStore
from test_delivery import delivery  # noqa: F401
from test_gitlab import API, REPO, PROJECT, BRANCH, BODY, issue_json, draft_json


def adapter():
    return GitLab(REPO, "TOKEN", API, env={"TOKEN": "fixture"})


def test_resolution_then_reassignment_never_routes_rest_to_alias(monkeypatch):
    scm, calls = adapter(), []
    token = {"id": 91, "user_id": 72, "active": True, "revoked": False,
             "expires_at": None, "scopes": ["api", "write_repository"], "access_level": 40}

    def request(method, path, params=None, body=None):
        calls.append((method, path))
        if path in ("/personal_access_tokens/self", "/projects/42/access_tokens/91"):
            return token
        if path == "/projects/group%2Fteam%2Frepo":
            assert len(calls) == 1
            return PROJECT
        assert path.startswith("/projects/42/")
        if path.endswith("/issues/3"):
            return issue_json()
        if path.endswith("/repository/branches"):
            return []
        if path.endswith("/merge_requests"):
            return [] if method == "GET" else draft_json()
        if path.endswith("/merge_requests/7"):
            return draft_json()
        return []

    monkeypatch.setattr(scm.transport, "request", request)
    assert scm.get_issue(3).number == 3
    assert scm.remote_head(BRANCH) is None
    assert scm.publish(scm.get_issue(3), "main", BRANCH, "reviewed", BODY).number == 7
    scm.discussions(7)
    scm.pipelines(7)
    assert [p for _, p in calls].count("/projects/group%2Fteam%2Frepo") == 1
    assert ("POST", "/projects/42/merge_requests") in calls


@pytest.mark.parametrize("field", ["source_project_id", "target_project_id"])
@pytest.mark.parametrize("wrong", [82, None, "42", True])
@pytest.mark.parametrize("existing", [False, True])
def test_created_and_updated_mr_response_requires_bound_ownership(monkeypatch, field, wrong, existing):
    scm = adapter()
    scm._project_data = PROJECT
    monkeypatch.setattr(scm, "require_safe_publication", lambda: None)
    monkeypatch.setattr(scm, "find_draft", lambda _: scm._draft(draft_json()) if existing else None)
    writes = []

    def api(path, method, data):
        writes.append((path, method))
        return draft_json(**{field: wrong})

    monkeypatch.setattr(scm, "_api", api)
    with pytest.raises(StageBlocked) as error:
        scm.publish(scm._issue(issue_json()), "main", BRANCH, "reviewed", BODY)
    assert error.value.code == "SourceMismatch"
    assert writes == [("/projects/42/merge_requests" + ("/7" if existing else ""),
                       "PUT" if existing else "POST")]


@pytest.mark.parametrize("project", [None, 82, "42", True])
@pytest.mark.parametrize("listed", [False, True])
def test_issue_response_ownership_is_required(monkeypatch, project, listed):
    scm = adapter()
    scm._project_data = PROJECT
    monkeypatch.setattr(scm, "_api", lambda *a, **kw: [issue_json(project_id=project)]
                        if listed else issue_json(project_id=project))
    with pytest.raises(StageBlocked) as error:
        scm.eligible_issues("factory:ready") if listed else scm.get_issue(3)
    assert error.value.code == "SourceMismatch"


@pytest.mark.parametrize("project", [None, 0, -1, True, "42", 82])
def test_numeric_bootstrap_requires_matching_positive_integer(monkeypatch, project):
    scm = GitLab("42", "TOKEN", API, env={"TOKEN": "fixture"})
    monkeypatch.setattr(scm, "_api", lambda *a, **kw: {**PROJECT, "id": project})
    with pytest.raises(StageBlocked) as error:
        _ = scm.canonical_repo
    assert error.value.code == "SourceMismatch"


@pytest.mark.parametrize("method", ["GET", "POST", "PUT"])
@pytest.mark.parametrize("target", ["/projects/82/issues", "/projects/42/issues?different=1"])
def test_same_origin_project_redirect_is_rejected_before_second_request(monkeypatch, method, target):
    calls = []

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            calls.append(req)
            headers = Message()
            headers["Location"] = API + target
            response = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, 302)
            response.msg = "Found"
            return response

    opener = urllib.request.build_opener(upstream._OriginRedirect(), HTTPS())
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    with pytest.raises(ValueError, match="endpoint-changing redirects"):
        upstream._request(API + "/projects/42/issues", method, {"body": "private"},
                          {"PRIVATE-TOKEN": "fixture"})
    assert len(calls) == 1


@pytest.mark.parametrize("saved", [None, API + "/projects/81", "https://other.example/api/v4/projects/42"])
def test_restart_refuses_missing_or_changed_destination_before_issue_read(delivery, monkeypatch, saved):
    from oh_factory.delivery import Delivery

    cfg, store, _, agents, _ = delivery
    p = cfg.projects["demo"]
    p.scm, p.repo, p.gitlab_api_url = "gitlab", REPO, API
    scm = adapter()
    scm._project_data = PROJECT
    original = {"status": "blocked", "workspace": "retained", "reviewed_sha": "approved",
                "checks": {"status": "passed", "sha": "approved"}}
    if saved is not None:
        original["destination"] = saved
    store.save_delivery("demo:issue-3", original)
    monkeypatch.setattr(scm, "get_issue", lambda _: pytest.fail("bound identity must be checked first"))
    restarted = StateStore(store.path)
    try:
        c = Coordinator(cfg, restarted, agents.factory, skip_preflight=True, scms={"demo": scm})
        with pytest.raises(StageBlocked) as error:
            Delivery(c, "demo")._intake(3)
        assert error.value.code == "SourceMismatch"
        assert restarted.delivery("demo:issue-3") == original
        assert not agents.calls
    finally:
        restarted.close()


def test_same_numeric_destination_survives_display_path_rename(delivery, monkeypatch):
    from oh_factory.delivery import Delivery

    cfg, store, _, agents, _ = delivery
    p = cfg.projects["demo"]
    p.scm, p.repo, p.gitlab_api_url = "gitlab", "renamed/project", API
    scm = GitLab(p.repo, "TOKEN", API, env={"TOKEN": "fixture"})
    scm._project_data = {**PROJECT, "path_with_namespace": p.repo}
    store.save_delivery("demo:issue-3", {"destination": API + "/projects/42"})
    monkeypatch.setattr(scm, "get_issue", lambda _: scm._issue(issue_json()))
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True, scms={"demo": scm})
    assert Delivery(c, "demo")._intake(3)[0].number == 3


def test_reassigned_alias_cannot_readmit_bound_feature_as_ordinary_issue(delivery, monkeypatch):
    from oh_factory.delivery import Delivery
    from oh_factory.feature import FeatureFactory

    cfg, store, _, agents, _ = delivery
    p = cfg.projects["demo"]
    p.scm, p.repo, p.gitlab_api_url = "gitlab", REPO, API
    p.feature.approval = "approved-spec"
    scm = adapter()
    scm._project_data = PROJECT
    monkeypatch.setattr(scm, "get_issue", lambda _: scm._issue(issue_json()))
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True, scms={"demo": scm})
    FeatureFactory(c).import_spec("bound", {"project": "demo", "approved": True,
        "tasks": [{"key": "a", "repo": REPO, "issue": 3}]})
    scm._project_data = {**PROJECT, "id": 82}
    with pytest.raises(StageBlocked) as error:
        Delivery(c, "demo")._intake(3)
    assert error.value.code == "SourceMismatch"
    assert store.feature("bound")["tasks"]["a"]["identity"].endswith("/projects/42#3")
    assert agents.calls == []


def test_tick_checks_saved_binding_before_feature_admission(delivery, monkeypatch):
    from oh_factory.delivery import Delivery

    cfg, store, _, agents, _ = delivery
    p = cfg.projects["demo"]
    p.scm, p.repo, p.gitlab_api_url = "gitlab", REPO, API
    scm = adapter()
    scm._project_data = PROJECT
    monkeypatch.setattr(scm, "eligible_issues", lambda _: [scm._issue(issue_json())])
    saved = {"destination": API + "/projects/81", "reviewed_sha": "retained"}
    store.save_delivery("demo:issue-3", saved)
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True, scms={"demo": scm})
    delivery_runner = Delivery(c, "demo")
    monkeypatch.setattr(delivery_runner, "_admit", lambda _: pytest.fail("stale binding must stop admission"))
    assert delivery_runner.tick() is None
    assert store.delivery("demo:issue-3") == saved
