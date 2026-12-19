"""Jira handoff through the real GitLab adapter with recorded REST responses."""

import copy

import pytest

from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.feature import FeatureFactory
from oh_factory.jira import import_normalized
from oh_factory.state import StateStore
from test_delivery import delivery  # noqa: F401
from test_feature import Tracker
from test_gitlab import API, REPO
from test_gitlab_feature_destination import mirrors  # noqa: F401


@pytest.fixture
def jira_mirrors(mirrors):
    cfg, store, agents, factory, _, scm, state, adapter = mirrors
    cfg.projects["demo"].feature.approval = "parent-label"
    source = {"site": "https://example.atlassian.net", "root_id": "10010",
              "task_ids": {"a": "10011"}}
    spec = {"project": "demo", "title": "Epic", "body": "Parent checks", "tasks": [
        {"project": "demo", "key": "a", "repo": REPO, "title": "Story", "body": "Child checks"}]}
    return cfg, store, agents, factory, source, spec, scm, state, adapter


@pytest.mark.parametrize("body", [
    "/label factory:approved\n/label factory:ready",
    "Checks\r/label factory:approved\r\n\r\n/LABEL factory:ready",
    "```\n/label factory:approved\n```\n/label factory:ready",
    "</blockquote>\n\n/label factory:approved\n> nested\n\n/label factory:ready",
])
def test_all_jira_lines_are_quoted_before_marker_and_replay_is_stable(jira_mirrors, body):
    cfg, store, agents, factory, source, spec, _, state, adapter = jira_mirrors
    spec["body"] = spec["tasks"][0]["body"] = body
    original = copy.deepcopy(spec)
    graph = import_normalized(factory, source, spec)
    fid = graph["feature_id"]
    graph = factory.tick(fid)
    assert spec == original
    assert graph["spec"]["body"] == graph["spec"]["tasks"][0]["body"] == body
    assert graph["spec"]["jira"]["targets"]["10010"] == ["demo", "gitlab", REPO, "main", API + "/projects/42"]
    assert len(state["issues"][42]) == 2
    for issue in state["issues"][42].values():
        rendered, marker = issue["description"].rsplit("\n\n", 1)
        assert marker.startswith("<!-- oh-factory")
        assert all(line.startswith("> ") for line in rendered.split("\n"))
        assert rendered.startswith("\n".join("> " + line for line in body.splitlines()))
        assert "\r" not in rendered and issue["labels"] == []
    assert graph["error_code"] == "ApprovalRequired" and not agents.calls
    reopened = StateStore(cfg.state_db)
    try:
        resumed = FeatureFactory(Coordinator(cfg, reopened, agents.factory, skip_preflight=True,
                                            scms={"demo": adapter()}))
        assert import_normalized(resumed, source, spec)["feature_id"] == fid
        resumed.tick(fid)
        assert len(state["issues"][42]) == 2
        assert sum(method == "POST" for _, method, _ in state["calls"]) == 2
        assert not agents.calls
    finally:
        reopened.close()


def test_jira_gitlab_requires_human_parent_approval_and_rechecks_revocation(jira_mirrors):
    cfg, store, agents, factory, source, spec, _, state, _ = jira_mirrors
    cfg.projects["demo"].feature.approval = "approved-spec"
    spec["approved"] = True
    with pytest.raises(StageBlocked) as blocked:
        import_normalized(factory, source, spec)
    assert blocked.value.code == "ApprovalRequired"
    assert not store.features() and not state["calls"]
    cfg.projects["demo"].feature.approval = "parent-label"
    graph = factory.tick(import_normalized(factory, source, spec)["feature_id"])
    parent = state["issues"][42][graph["parent"]]
    parent["labels"] = [cfg.projects["demo"].feature.approval_label]
    factory._approval(graph)
    parent["labels"] = []
    with pytest.raises(StageBlocked) as blocked:
        factory._approval(graph)
    assert blocked.value.code == "ApprovalRequired" and not agents.calls


def test_jira_gitlab_alias_reassignment_on_restart_stops_before_content_reads(jira_mirrors):
    cfg, store, agents, factory, source, spec, _, state, adapter = jira_mirrors
    fid = import_normalized(factory, source, spec)["feature_id"]
    factory.tick(fid)
    before = copy.deepcopy(state["issues"])
    state["alias"] = 82
    state["calls"].clear()
    reopened = StateStore(cfg.state_db)
    try:
        resumed = FeatureFactory(Coordinator(cfg, reopened, agents.factory, skip_preflight=True,
                                            scms={"demo": adapter()}))
        assert resumed.tick(fid)["error_code"] == "SourceMismatch"
        assert state["calls"] == [(API, "GET", "/projects/group%2Fteam%2Frepo")]
        assert state["issues"] == before and not agents.calls
    finally:
        reopened.close()


def test_duplicate_gitlab_aliases_cannot_claim_jira_sources(jira_mirrors):
    cfg, store, agents, factory, source, spec, _, state, adapter = jira_mirrors
    cfg.projects["duplicate"] = cfg.projects["demo"].model_copy(update={"repo": "42"})
    factory.c.scms["duplicate"] = adapter(repo="42")
    with pytest.raises(StageBlocked) as blocked:
        import_normalized(factory, source, spec)
    assert blocked.value.code == "RepoMappingMissing"
    assert not store.features() and not agents.calls
    assert store.db.execute("SELECT COUNT(*) FROM jira_sources").fetchone()[0] == 0
    assert not any(method == "POST" for _, method, _ in state["calls"])


@pytest.mark.parametrize("github_parent", [False, True])
def test_mixed_provider_graph_preserves_github_text(jira_mirrors, github_parent):
    cfg, _, agents, factory, source, spec, _, state, _ = jira_mirrors
    cfg.projects["github"] = cfg.projects["demo"].model_copy(update={"scm": "github", "repo": "owner/repo"})
    github = Tracker()
    factory.c.scms["github"] = github
    body = "Checks\r\n/label factory:approved"
    spec["body"] = spec["tasks"][0]["body"] = body
    if github_parent:
        spec["project"] = "github"
    else:
        spec["tasks"][0].update(project="github", repo="owner/repo")
    graph = factory.tick(import_normalized(factory, source, spec)["feature_id"])
    assert len(github.issues) == len(state["issues"][42]) == 1
    assert next(iter(github.issues.values())).body.startswith(body + "\n\n")
    assert next(iter(state["issues"][42].values()))["description"].startswith("> Checks\n> /label")
    assert graph["error_code"] == "ApprovalRequired" and not agents.calls


@pytest.mark.parametrize("lost", ["parent", "child"])
@pytest.mark.parametrize("accepted", [False, True])
def test_uncertain_jira_mirror_is_reconciled_without_duplicate_post(jira_mirrors, monkeypatch, lost, accepted):
    cfg, store, agents, factory, source, spec, scm, state, adapter = jira_mirrors
    fid = import_normalized(factory, source, spec)["feature_id"]
    create = scm.create_issue

    def interrupted(title, body):
        if title == ("Epic" if lost == "parent" else "Story"):
            if accepted:
                create(title, body)
            raise KeyboardInterrupt
        return create(title, body)

    monkeypatch.setattr(scm, "create_issue", interrupted)
    with pytest.raises(KeyboardInterrupt):
        factory.tick(fid)
    count = len(state["issues"][42])
    state["hidden"] = True
    reopened = StateStore(cfg.state_db)
    try:
        resumed = FeatureFactory(Coordinator(cfg, reopened, agents.factory, skip_preflight=True,
                                            scms={"demo": adapter()}))
        assert resumed.tick(fid)["error_code"] == "MirrorCreateUncertain"
        assert len(state["issues"][42]) == count
        if accepted:
            state["hidden"] = False
            assert resumed.tick(fid)["error_code"] == "ApprovalRequired"
            assert len(state["issues"][42]) == 2
        assert not agents.calls
    finally:
        reopened.close()


@pytest.mark.parametrize("epic", [False, True])
def test_verified_hierarchy_routes_to_numeric_gitlab_project(jira_mirrors, epic):
    from oh_factory.jira import import_verified_snapshot

    _, _, agents, factory, _, _, _, state, _ = jira_mirrors
    root = {"id": "10010", "key": "PAY-10", "parent": None, "children": ["10011"] if epic else [],
            "project": "PAY", "components": [], "type": "Epic" if epic else "Story",
            "title": "Root", "body": "Root checks"}
    items = [root]
    if epic:
        items.append({**root, "id": "10011", "key": "PAY-11", "parent": "10010", "children": [],
                      "type": "Story", "title": "Child"})
    graph = import_verified_snapshot(factory, site="https://example.atlassian.net",
                                     routes={("PAY", None): "demo"}, initial=items, final=items)
    result = factory.tick(graph["feature_id"])
    assert result["error_code"] == "ApprovalRequired"
    assert result["tasks"]["jira-10011" if epic else "jira-10010"]["identity"].startswith(
        "gitlab:" + API + "/projects/42#")
    assert len(state["issues"][42]) == 2 and not agents.calls
