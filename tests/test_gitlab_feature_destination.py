"""Feature mirror identities survive path reassignment without provider access."""

import copy

import pytest

from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.feature import FeatureFactory
from oh_factory.gitlab import GitLab
from oh_factory.state import StateStore
from test_delivery import delivery  # noqa: F401
from test_gitlab import API, PROJECT, REPO, issue_json


@pytest.fixture
def mirrors(delivery, monkeypatch):
    cfg, store, _, agents, _ = delivery
    project = cfg.projects["demo"]
    project.scm, project.repo, project.gitlab_api_url = "gitlab", REPO, API
    project.feature.approval, project.feature.tracker_writes = "approved-spec", True
    state = {"alias": 42, "calls": [], "issues": {}, "hidden": False}

    def adapter(repo=REPO, api=API):
        scm = GitLab(repo, "TOKEN", api, env={"TOKEN": "fixture"})

        def request(method, path, params=None, body=None):
            state["calls"].append((api, method, path))
            if path == scm.transport.path(repo, "").rstrip("/"):
                return {**PROJECT, "id": state["alias"]}
            project_id = int(path.split("/")[2])
            issues = state["issues"].setdefault(project_id, {})
            if path.endswith("/issues"):
                if method == "POST":
                    number = max(issues, default=0) + 1
                    issues[number] = issue_json(iid=number, project_id=project_id, labels=[],
                        title=body["title"], description=body["description"])
                    return copy.deepcopy(issues[number])
                return [] if state["hidden"] else list(copy.deepcopy(issues).values())
            if "/issues/" in path:
                return copy.deepcopy(issues[int(path.rsplit("/", 1)[1])])
            if path.endswith("/merge_requests"):
                return []
            pytest.fail(f"unexpected fixture request: {method} {path}")

        monkeypatch.setattr(scm.transport, "request", request)
        return scm

    scm = adapter()
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True, scms={"demo": scm})
    factory = FeatureFactory(c)
    spec = {"project": "demo", "approved": True, "tasks": [
        {"key": "a", "repo": REPO, "title": "Child", "body": "Acceptance checks"}]}
    return cfg, store, agents, factory, spec, scm, state, adapter


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("change", ["project", "origin", "legacy"])
def test_restart_validates_destination_before_any_project_content(mirrors, bound, change):
    cfg, store, agents, factory, spec, _, state, adapter = mirrors
    saved = factory.import_spec("f", spec)
    assert saved["destinations"] == {"demo": API + "/projects/42"}
    if bound:
        factory.tick("f")
    if change == "legacy":
        saved = store.feature("f")
        saved.pop("destinations")
        store.save_feature("f", saved)
    before = store.feature("f")
    issues = copy.deepcopy(state["issues"])
    state["alias"] = 82 if change == "project" else 42
    api = "https://other.example/api/v4" if change == "origin" else API
    store.close()
    reopened = StateStore(cfg.state_db)
    try:
        c = Coordinator(cfg, reopened, agents.factory, skip_preflight=True, scms={"demo": adapter(api=api)})
        resumed = FeatureFactory(c)
        # Reimport is read-only and cannot recapture today's namespace occupant.
        assert resumed.import_spec("f", spec) == before
        state["calls"].clear()
        result = resumed.tick("f")
        assert result["error_code"] == "SourceMismatch"
        assert state["calls"] == [(api, "GET", "/projects/group%2Fteam%2Frepo")]
        assert state["issues"] == issues
        assert result["tasks"] == before["tasks"]
        assert result.get("destinations") == before.get("destinations")
        assert not agents.calls
    finally:
        reopened.close()


@pytest.mark.parametrize("boundary", ["lookup", "create"])
def test_identity_rechecked_before_create_or_binding_returned_mirror(mirrors, monkeypatch, boundary):
    _, store, agents, factory, spec, scm, state, _ = mirrors
    factory.import_spec("f", spec)
    original = scm.find_issue if boundary == "lookup" else scm.create_issue

    def changed(*args):
        result = original(*args)
        scm._project_data = {**PROJECT, "id": 82}
        return result

    monkeypatch.setattr(scm, "find_issue" if boundary == "lookup" else "create_issue", changed)
    result = factory.tick("f")
    assert result["error_code"] == "SourceMismatch"
    assert result["tasks"]["a"].get("identity") is None
    assert store.feature_member("gitlab:" + API + "/projects/82#1") is None
    writes = [(method, path) for _, method, path in state["calls"] if method == "POST"]
    assert writes == ([] if boundary == "lookup" else [("POST", "/projects/42/issues")])
    assert not agents.calls


@pytest.mark.parametrize("accepted", [False, True])
def test_uncertain_create_uses_shared_ledger_and_does_not_repost(mirrors, monkeypatch, accepted):
    cfg, store, agents, factory, spec, scm, state, adapter = mirrors
    factory.import_spec("f", spec)
    create = scm.create_issue

    def interrupted(*args):
        assert store.pending_mirror("f", "a")["target"] == (
            '["demo", "gitlab:' + API + '/projects/42#1", "main"]')
        if accepted:
            create(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(scm, "create_issue", interrupted)
        with pytest.raises(KeyboardInterrupt):
            factory.tick("f")
    state["hidden"] = True
    reopened = StateStore(cfg.state_db)
    try:
        resumed = FeatureFactory(Coordinator(cfg, reopened, agents.factory, skip_preflight=True,
                                            scms={"demo": adapter()}))
        result = resumed.tick("f")
        assert result["error_code"] == "MirrorCreateUncertain"
        assert len(state["issues"][42]) == int(accepted)
        assert reopened.pending_mirror("f", "a") is not None
        if accepted:
            state["hidden"] = False
            result = resumed.tick("f")
            assert result["tasks"]["a"]["identity"] == "gitlab:" + API + "/projects/42#1"
            assert reopened.pending_mirror("f", "a") is None
            assert len(state["issues"][42]) == 1
        assert not agents.calls
    finally:
        reopened.close()


def test_alias_reassignment_during_create_keeps_bound_numeric_route(mirrors, monkeypatch):
    _, _, agents, factory, spec, scm, state, _ = mirrors
    factory.import_spec("f", spec)
    create = scm.create_issue

    def create_after_reassignment(*args):
        state["alias"] = 82
        return create(*args)

    monkeypatch.setattr(scm, "create_issue", create_after_reassignment)
    result = factory.tick("f")
    assert result["tasks"]["a"]["identity"] == "gitlab:" + API + "/projects/42#1"
    assert len(state["issues"][42]) == 1 and 82 not in state["issues"]
    assert not agents.calls


def test_parent_binding_checked_even_with_approved_spec_and_no_parent(mirrors):
    cfg, store, agents, factory, spec, scm, state, _ = mirrors
    from test_feature import Tracker
    cfg.projects["child"] = cfg.projects["demo"].model_copy(update={"scm": "github", "repo": "child/repo"})
    factory.c.scms["child"] = Tracker("child/repo")
    spec["tasks"][0]["repo"] = "child/repo"
    saved = factory.import_spec("f", spec)
    assert saved["destinations"] == {"demo": API + "/projects/42"}
    scm._project_data = {**PROJECT, "id": 82}
    result = factory.tick("f")
    assert result["error_code"] == "SourceMismatch"
    assert factory.c.scms["child"].writes == 0 and not agents.calls


def test_all_child_destinations_are_bound_before_first_mirror(mirrors):
    cfg, _, agents, factory, spec, _, state, adapter = mirrors
    cfg.projects["other"] = cfg.projects["demo"].model_copy(update={"repo": "group/other"})
    other = adapter(repo="group/other")
    other._project_data = {**PROJECT, "id": 81, "path_with_namespace": "group/other"}
    factory.c.scms["other"] = other
    spec["tasks"].append({"key": "b", "repo": "group/other", "title": "Second", "body": "Checks"})
    saved = factory.import_spec("f", spec)
    assert saved["destinations"] == {"demo": API + "/projects/42", "other": API + "/projects/81"}
    other._project_data = {**PROJECT, "id": 82, "path_with_namespace": "group/other"}
    state["calls"].clear()
    assert factory.tick("f")["error_code"] == "SourceMismatch"
    assert state["calls"] == [] and not agents.calls


def test_duplicate_numeric_mappings_fail_before_mirror(mirrors):
    cfg, _, agents, factory, spec, _, state, adapter = mirrors
    cfg.projects["other"] = cfg.projects["demo"].model_copy(update={"repo": "42"})
    factory.c.scms["other"] = adapter(repo="42")
    result = factory.import_spec("f", spec)
    assert result["error_code"] == "RepoMappingMissing"
    assert not any(method == "POST" for _, method, _ in state["calls"])
    assert not agents.calls


def test_expired_scheduler_cannot_bind_returned_mirror(mirrors, monkeypatch):
    _, store, agents, factory, spec, scm, state, _ = mirrors
    factory.import_spec("f", spec)
    create = scm.create_issue

    def expire_after_create(*args):
        result = create(*args)
        with store.db:
            store.db.execute("UPDATE leases SET expires=0 WHERE job_id='feature:f:scheduler'")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(scm, "create_issue", expire_after_create)
        with pytest.raises(StageBlocked) as error:
            factory.tick("f")
    assert error.value.code == "LeaseLost"
    assert store.feature("f")["tasks"]["a"].get("identity") is None
    assert store.pending_mirror("f", "a") is not None
    result = factory.tick("f")
    assert result["tasks"]["a"]["identity"] == "gitlab:" + API + "/projects/42#1"
    assert len(state["issues"][42]) == 1 and not agents.calls


def test_parent_approval_read_rejects_changed_project(mirrors, monkeypatch):
    cfg, _, _, factory, spec, scm, _, _ = mirrors
    saved = factory.import_spec("f", spec)
    cfg.projects["demo"].feature.approval = "parent-label"
    saved["parent"] = 1
    scm._project_data = {**PROJECT, "id": 82}
    monkeypatch.setattr(scm, "get_issue", lambda number: pytest.fail("replacement parent read"))
    with pytest.raises(StageBlocked) as error:
        factory._approval(saved)
    assert error.value.code == "SourceMismatch"
