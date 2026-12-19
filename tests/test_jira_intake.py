"""Credential-free contracts for Jira intake, mirror admission and receipts."""

import fcntl

import pytest

from test_delivery import delivery
from oh_factory.errors import StageBlocked
from oh_factory.state import StateStore


@pytest.fixture
def omitted_child():
    # The direct relationship read knows about newly attached PAY-12.
    return {
        "root_id": "10010",
        "child_ids": ["10011", "10012"],
        "search": {"isLast": True, "issues": [
            {"id": "10011", "key": "PAY-11", "fields": {"parent": {"id": "10010"}}},
        ]},
    }


def test_final_search_page_missing_known_child_blocks(omitted_child):
    from oh_factory.jira import verify_child_ids

    observed = [issue["id"] for issue in omitted_child["search"]["issues"]]
    with pytest.raises(StageBlocked) as blocked:
        verify_child_ids(omitted_child["root_id"], omitted_child["child_ids"], observed)
    assert blocked.value.code == "HierarchyIncomplete"
    assert "10012" in str(blocked.value)


def test_approved_spec_root_rejected_before_initial_claim(delivery):
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import import_normalized

    cfg, store, scm, agents, coordinator = delivery
    coordinator.scms["demo"] = scm
    owner = cfg.projects["demo"]
    owner.feature.approval = "approved-spec"
    manifest = {"project": "demo", "title": "Story", "body": "Acceptance checks",
                "tasks": [{"key": "a", "project": "demo", "repo": "owner/repo", "title": "Story", "body": "Checks"}]}
    source = {"site": "https://example.atlassian.net", "root_id": "10010",
              "task_ids": {"a": "10010"}}
    factory = FeatureFactory(coordinator)
    with pytest.raises(StageBlocked) as blocked:
        import_normalized(factory, source, manifest)
    assert blocked.value.code == "ApprovalRequired"
    assert store.features() == []
    assert not agents.calls and scm.pushes == scm.creates == 0
    assert store.db.execute("SELECT COUNT(*) FROM jira_sources").fetchone()[0] == 0

    owner.feature.approval = "parent-label"
    graph = import_normalized(factory, source, manifest)
    assert import_normalized(factory, source, manifest)["feature_id"] == graph["feature_id"]
    assert len(store.features()) == 1


def test_gitlab_parent_and_child_mirror_text_cannot_set_labels(delivery, monkeypatch):
    from dataclasses import replace

    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import import_normalized
    from test_feature import Tracker

    cfg, _, _, agents, coordinator = delivery
    project = cfg.projects["demo"]
    project.scm = "gitlab"
    project.gitlab_api_url = "https://gitlab.example/api/v4"
    project.feature.tracker_writes = True
    project.feature.approval = "parent-label"
    scm = Tracker()
    scm.canonical_repo = "https://gitlab.example/api/v4/projects/81"
    scm.repo_aliases = {scm.repo, "81", scm.canonical_repo}
    coordinator.scms["demo"] = scm
    create = scm.create_issue

    def create_with_commands(title, body):
        issue = create(title, body)
        labels = tuple(line.split(maxsplit=1)[1] for line in body.splitlines()
                       if line.lstrip().startswith("/label "))
        scm.issues[issue.number] = replace(issue, labels=labels)
        return scm.issues[issue.number]

    monkeypatch.setattr(scm, "create_issue", create_with_commands)
    parent = "Parent criteria\n/label factory:approved"
    child = "Child criteria\r\n/label factory:ready"
    source = {"site": "https://example.atlassian.net", "root_id": "10010",
              "task_ids": {"a": "10011"}}
    manifest = {"project": "demo", "title": "Epic", "body": parent, "tasks": [
        {"project": "demo", "repo": scm.repo, "key": "a", "title": "Story", "body": child}]}
    factory = FeatureFactory(coordinator)
    graph = import_normalized(factory, source, manifest)
    saved = factory.tick(graph["feature_id"])
    assert saved["spec"]["body"] == parent
    assert saved["spec"]["tasks"][0]["body"] == child
    assert scm.writes == 2
    for issue in scm.issues.values():
        assert "criteria" in issue.body and not issue.labels
    assert not agents.calls


def test_final_snapshot_rejects_new_conflicting_component(delivery):
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import import_verified_snapshot
    from test_feature import Tracker

    cfg, store, _, agents, coordinator = delivery
    scm = Tracker()
    coordinator.scms["demo"] = scm
    cfg.projects["demo"].feature.tracker_writes = True
    cfg.projects["demo"].feature.approval = "parent-label"
    cfg.projects["demo"].jira_comments = True
    cfg.projects["other"] = cfg.projects["demo"].model_copy(update={"repo": "other/repo"})
    coordinator.scms["other"] = Tracker("other/repo")
    root = {"id": "10010", "parent": None, "children": ["10011"], "project": "PAY",
            "components": [], "type": "Epic", "key": "PAY-10", "title": "Epic", "body": "Checks"}
    child = {"id": "10011", "parent": "10010", "children": [], "project": "PAY",
             "components": ["42"], "type": "Story", "key": "PAY-11", "title": "A", "body": "Checks"}
    writes = []
    with pytest.raises(StageBlocked) as blocked:
        import_verified_snapshot(
            FeatureFactory(coordinator), site="https://example.atlassian.net",
            routes={("PAY", None): "demo", ("PAY", "42"): "demo", ("PAY", "43"): "other"},
            initial=[root, child], final=[root, {**child, "components": ["42", "43"]}],
            post_comment=writes.append,
        )
    assert blocked.value.code == "RepoMappingAmbiguous"
    assert store.db.execute("SELECT count(*) FROM jira_sources").fetchone()[0] == 0
    assert store.features() == [] and not writes and not agents.calls
    for target in (scm, coordinator.scms["other"]):
        assert target.writes == target.pushes == target.creates == 0


@pytest.mark.parametrize("drift", [False, True])
def test_receipt_rechecks_drift_after_claim(delivery, monkeypatch, drift):
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import acknowledge, import_normalized
    from oh_factory.coordinator import Coordinator

    cfg, store, scm, _, coordinator = delivery
    coordinator.scms["demo"] = scm
    project = cfg.projects["demo"]
    project.feature.approval = "parent-label"
    source = {"site": "https://example.atlassian.net", "root_id": "10010",
              "task_ids": {"a": "10010"}}
    manifest = {"project": "demo", "title": "Story", "body": "Checks", "tasks": [
        {"project": "demo", "repo": project.repo, "key": "a", "title": "Story", "body": "Checks"}]}
    factory = FeatureFactory(coordinator)
    graph = import_normalized(factory, source, manifest)
    project.jira_comments = True
    claim = store.claim_jira_receipt
    tokens = []

    def claim_then_block(*args, **kwargs):
        token = claim(*args, **kwargs)
        if token:
            tokens.append(token)
            if drift:
                writer = StateStore(store.path)
                try:
                    other = Coordinator(cfg, writer, coordinator.executor_factory, scms={"demo": scm})
                    try:
                        import_normalized(FeatureFactory(other), source,
                                          {**manifest, "body": "Changed requirements"})
                    except StageBlocked as exc:
                        assert exc.code == "RequirementsChanged"
                    assert writer.feature(graph["feature_id"])["error_code"] == "RequirementsChanged"
                finally:
                    writer.close()
        return token

    monkeypatch.setattr(store, "claim_jira_receipt", claim_then_block)
    posts = []

    def post(*args, **kwargs):
        # A drift writer opening a second descriptor must be excluded through the POST.
        writer = StateStore(store.path)
        flock = fcntl.flock
        try:
            with monkeypatch.context() as patch:
                patch.setattr(fcntl, "flock", lambda fd, op: flock(fd, op | fcntl.LOCK_NB))
                with pytest.raises(BlockingIOError), writer.feature_guard(graph["feature_id"]):
                    pytest.fail("root guard released before acknowledgment")
        finally:
            writer.close()
        posts.append(args)
        return {"id": "123"}

    acknowledge(factory, source, post_comment=post)
    acknowledge(factory, source, post_comment=post)
    assert len(tokens) == 1
    assert len(posts) == (0 if drift else 1)


SITE = "https://example.atlassian.net"


def jira_item(issue_id, key, *, parent=None, children=(), components=(), kind="Story", body="Checks"):
    return {"id": issue_id, "parent": parent, "children": list(children), "project": "PAY",
            "components": list(components), "type": kind, "key": key, "title": key, "body": body}


@pytest.mark.parametrize("shape", ["standalone", "mixed-parent"])
def test_unverified_gitlab_destination_refused_before_claim(delivery, monkeypatch, shape):
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import import_verified_snapshot
    from test_feature import Tracker

    cfg, store, _, agents, coordinator = delivery
    demo = cfg.projects["demo"]
    demo.feature.tracker_writes = True
    demo.feature.approval = "parent-label"
    demo.jira_comments = True
    cfg.projects["lab"] = demo.model_copy(update={
        "scm": "gitlab", "repo": "group/lab", "gitlab_api_url": "https://gitlab.example/api/v4"})
    from oh_factory.gitlab import GitLab
    lab = GitLab("group/lab", "TOKEN", "https://gitlab.example/api/v4", env={"TOKEN": "fixture"})
    calls = []
    def unresolved(method, path, **kwargs):
        calls.append((method, path))
        assert method == "GET" and path == "/projects/group%2Flab"
        return {"id": True}
    monkeypatch.setattr(lab.transport, "request", unresolved)
    trackers = {"demo": Tracker(), "lab": lab}
    coordinator.scms.update(trackers)
    if shape == "standalone":
        items = [jira_item("10010", "PAY-10", components=["42"])]
    else:
        items = [jira_item("10010", "PAY-10", kind="Epic", children=["10011", "10012"]),
                 jira_item("10011", "PAY-11", parent="10010"),
                 jira_item("10012", "PAY-12", parent="10010", components=["42"])]
    posts = []
    with pytest.raises(StageBlocked) as blocked:
        import_verified_snapshot(
            FeatureFactory(coordinator), site=SITE,
            routes={("PAY", None): "demo", ("PAY", "42"): "lab"},
            initial=items, final=items, post_comment=posts.append,
        )
    assert blocked.value.code == "SourceMismatch"
    assert calls == [("GET", "/projects/group%2Flab")]
    assert store.db.execute("SELECT count(*) FROM jira_sources").fetchone()[0] == 0
    assert store.features() == [] and not posts and not agents.calls
    assert trackers["demo"].writes == trackers["demo"].pushes == trackers["demo"].creates == 0


@pytest.mark.parametrize("retry", ["equal", "still-incomplete", "changed", "ambiguous"])
def test_hierarchy_incomplete_recovers_only_for_equal_verified_graph(delivery, retry):
    from oh_factory.coordinator import Coordinator
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import import_verified_snapshot
    from test_feature import Tracker

    cfg, store, _, agents, coordinator = delivery
    demo = cfg.projects["demo"]
    demo.feature.tracker_writes = True
    demo.feature.approval = "parent-label"
    demo.jira_comments = True
    cfg.projects["other"] = demo.model_copy(update={"repo": "other/repo"})
    scm = Tracker()
    coordinator.scms.update({"demo": scm, "other": Tracker("other/repo")})
    routes = {("PAY", None): "demo", ("PAY", "42"): "demo", ("PAY", "43"): "other"}
    root = jira_item("10010", "PAY-10", kind="Epic", children=["10011"])
    child = jira_item("10011", "PAY-11", parent="10010", components=["42"])
    posts = []

    def run(factory, items):
        return import_verified_snapshot(factory, site=SITE, routes=routes, initial=items,
                                        final=items, post_comment=posts.append)

    factory = FeatureFactory(coordinator)
    feature_id = run(factory, [root, child])["feature_id"]
    factory.tick(feature_id)
    before = store.feature(feature_id)
    assert scm.writes == 2 and len(posts) == 1

    def durable(db):
        return (db.execute("SELECT site, source_id, feature_id, task_key FROM jira_sources"
                           " ORDER BY source_id").fetchall(),
                db.execute("SELECT * FROM jira_receipts").fetchall())

    owned = durable(store.db)
    # A newly attached child is known to the relationship read but absent from search.
    incomplete = [{**root, "children": ["10011", "10012"]}, child]
    with pytest.raises(StageBlocked) as blocked:
        run(factory, incomplete)
    assert blocked.value.code == "HierarchyIncomplete"
    assert store.feature(feature_id)["error_code"] == "HierarchyIncomplete"

    retries = {
        "equal": ([root, child], None),
        "still-incomplete": (incomplete, "HierarchyIncomplete"),
        "changed": ([root, {**child, "body": "Changed acceptance"}], "RequirementsChanged"),
        "ambiguous": ([root, {**child, "components": ["42", "43"]}], "RepoMappingAmbiguous"),
    }
    items, expected = retries[retry]
    reopened = StateStore(store.path)
    try:
        restarted = FeatureFactory(Coordinator(cfg, reopened, agents.factory, scms=coordinator.scms,
                                               skip_preflight=True))
        if expected:
            with pytest.raises(StageBlocked) as again:
                run(restarted, items)
            assert again.value.code == expected
        else:
            run(restarted, items)

        def check_projection():
            graph = reopened.feature(feature_id)
            if expected:
                assert graph["error_code"] == expected
                assert graph["tasks"] == before["tasks"]
            else:
                # Recovery restores the stored progress projection exactly.
                assert graph == before

        check_projection()
        # Only a transient hierarchy block can be cleared, and only by a fully equal graph.
        if retry == "still-incomplete":
            run(restarted, [root, child])
            expected = None
        elif expected:
            with pytest.raises(StageBlocked):
                run(restarted, [root, child])
        check_projection()
        assert durable(reopened.db) == owned
        for key, task in before["tasks"].items():
            assert reopened.feature_member(task["identity"]) == (feature_id, key)
        restarted.tick(feature_id)
        assert scm.writes == 2 and len(posts) == 1
        assert not agents.calls
    finally:
        reopened.close()


def test_restarted_sender_with_comments_disabled_never_posts(delivery):
    from oh_factory.coordinator import Coordinator
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import acknowledge, import_normalized

    cfg, store, scm, agents, coordinator = delivery
    coordinator.scms["demo"] = scm
    cfg.projects["demo"].feature.approval = "parent-label"
    cfg.projects["demo"].jira_comments = True
    source = {"site": SITE, "root_id": "10010", "task_ids": {"a": "10010"}}
    manifest = {"project": "demo", "title": "Story", "body": "Checks", "tasks": [
        {"project": "demo", "repo": "owner/repo", "key": "a", "title": "Story", "body": "Checks"}]}
    factory = FeatureFactory(coordinator)
    graph = import_normalized(factory, source, manifest)

    def stopped_before_send(*args, **kwargs):
        # The operator stops the old sender after its claim, before any request leaves.
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        acknowledge(factory, source, post_comment=stopped_before_send)

    # Supported revocation: drain old senders, edit config, start a new process.
    disabled = cfg.model_copy(deep=True)
    disabled.projects["demo"].jira_comments = False
    posts, lookups = [], []
    for config, find_comment in ((disabled, None), (cfg, lambda marker: lookups.append(marker))):
        restarted = StateStore(store.path)
        try:
            other = FeatureFactory(Coordinator(config, restarted, agents.factory, scms={"demo": scm},
                                               skip_preflight=True))
            assert import_normalized(other, source, manifest)["feature_id"] == graph["feature_id"]
            kwargs = {"find_comment": find_comment} if find_comment else {}
            acknowledge(other, source, post_comment=posts.append, **kwargs)
            receipts = restarted.db.execute("SELECT status FROM jira_receipts").fetchall()
        finally:
            restarted.close()
        assert not posts
        assert len(receipts) == 1 and receipts[0][0] != "sent"
    # Re-enabling comments lets a read-only lookup confirm or leave the receipt uncertain.
    assert len(lookups) == 1


class JiraFixture:
    def __init__(self):
        self.items = {}
        self.discovery = []
        self.comments = []
        self.missing = set()
        self.denied = set()
        self.page_fault = None
        self.close_components = {}
        self.before_close = None
        self.after_post = None

    def add(self, sid, *, kind="Story", parent=None, project="PAY", components=(), ready=True, deps=()):
        from oh_factory._vendor.jira import comment_payload

        key = f"{project}-{sid}"
        type_id, level = {"Story": ("10", 0), "Epic": ("11", 1), "Subtask": ("12", -1)}[kind]
        self.items[sid] = {"id": sid, "key": key, "fields": {
            "parent": {"id": parent} if parent else None,
            "issuetype": {"id": type_id, "hierarchyLevel": level},
            "project": {"key": project}, "components": [{"id": c} for c in components],
            "summary": f"Requirements {sid}", "description": "Depends on: #42",
            "customfield_123": comment_payload("Acceptance checks")["body"],
            "issuelinks": [{"type": {"id": "50"}, "inwardIssue": {"id": d}} for d in deps],
            "status": {"statusCategory": {"key": "new"}}, "labels": ["ready"] if ready else [],
            "updated": "2030-01-01T11:00:00.123+0100",
        }}
        return key

    def children(self, sid):
        return [i for i, item in self.items.items() if item["fields"]["parent"] == {"id": sid}]

    def relation(self, sid):
        f = self.items[sid]["fields"]
        return {"id": int(sid), "parent": int(f["parent"]["id"]) if f["parent"] else None,
                "type": int(f["issuetype"]["id"]), "level": f["issuetype"]["hierarchyLevel"],
                "children": list(map(int, self.children(sid)))}

    def __call__(self, method, path, data=None):
        from urllib.parse import parse_qs, urlsplit

        parsed = urlsplit(path)
        route, query = parsed.path, parse_qs(parsed.query)
        if route == "myself":
            return {"accountId": "reader"}
        if route == "expression/evaluate":
            sid = str(data["context"]["issue"]["id"])
            assert "issue.childIssues" in data["expression"]
            if "let describe" not in data["expression"]:
                return {"value": self.relation(sid)}
            if self.before_close:
                self.before_close()
            return {"value": [
                {**self.relation(i), "project": self.items[i]["fields"]["project"]["key"],
                 "components": self.close_components.get(i, [c["id"] for c in self.items[i]["fields"]["components"]]),
                 "labels": self.items[i]["fields"]["labels"], "status": "new", "revision": "2030-01-01T10:00:00.123Z"}
                for i in [sid, *self.children(sid)]
            ]}
        if route == "search/jql":
            jql = data["jql"]
            if jql.startswith("parent = "):
                ids = [i for i in self.children(jql.split()[-1]) if i not in self.missing]
                if self.page_fault == "repeated":
                    return {"isLast": False, "issues": [], "nextPageToken": "again"}
                if self.page_fault == "malformed":
                    return {"issues": []}
                if self.page_fault == "duplicate":
                    ids += ids[:1]
            else:
                assert jql == 'labels = "ready" AND statusCategory != Done'
                ids = self.discovery
            offset = int(data.get("nextPageToken", "0"))
            page = {"issues": [self.items[i] for i in ids[offset:offset + 1]], "isLast": offset + 1 >= len(ids)}
            if not page["isLast"]:
                page["nextPageToken"] = str(offset + 1)
            return page
        assert route.startswith("issue/")
        sid = route.split("/")[1]
        if route.endswith("/comment"):
            if method == "POST":
                comment = {**data, "id": str(len(self.comments) + 1), "author": {"accountId": "reader"}}
                self.comments.append((sid, comment))
                if self.after_post:
                    self.after_post()
                return comment
            comments = [c for i, c in self.comments if i == sid]
            offset = int(query["startAt"][0])
            return {"startAt": offset, "total": len(comments), "comments": comments[offset:offset + 1]}
        if sid not in self.items:
            sid = next(i for i, item in self.items.items() if item["key"] == sid)
        if sid in self.denied:
            raise StageBlocked("Jira request failed (HTTP 403)", "HierarchyIncomplete")
        assert set(query["fields"][0].split(",")) >= {"parent", "components", "issuelinks", "customfield_123"}
        return self.items[sid]


def site_config(**overrides):
    from oh_factory.config import JiraSite

    return JiraSite.model_validate({
        "origin": SITE, "email_env": "JIRA_READER_EMAIL", "token_env": "JIRA_READER_TOKEN",
        "enabled": True, "live_acceptance": "fixture-only", "reader_account_id": "reader",
        "comment_author_account_id": "reader", "ready_label": "ready",
        "epic_type_id": "11", "story_type_id": "10", "subtask_type_id": "12",
        "hierarchy": "expression-child-issues", "closing_read": "verified-updated-revision",
        "acceptance_field": "customfield_123", "dependency_links": {"50": "inward"},
        "routes": [{"project_key": "PAY", "project": "demo"},
                   {"project_key": "PAY", "component_id": "42", "project": "other"}],
        **overrides,
    })


@pytest.fixture
def intake(delivery):
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import JiraIntake
    from test_feature import Tracker

    cfg, _, _, _, coordinator = delivery
    site = cfg.jira["work"] = site_config()
    demo = cfg.projects["demo"]
    demo.feature.tracker_writes = True
    cfg.projects["other"] = demo.model_copy(deep=True, update={"repo": "other/repo", "base_branch": "release"})
    coordinator.scms.update({"demo": Tracker(), "other": Tracker("other/repo")})
    jira = JiraFixture()
    factory = FeatureFactory(coordinator)
    return JiraIntake(factory, site, jira), jira, factory


@pytest.mark.parametrize("kind,child_kind", [("Story", None), ("Story", "Subtask"), ("Epic", "Story")])
def test_transport_resolves_supported_hierarchies_and_replays(intake, kind, child_kind):
    reader, jira, factory = intake
    key = jira.add("100", kind=kind)
    if child_kind:
        jira.add("101", kind=child_kind, parent="100", components=["42"], ready=False)
        jira.add("102", kind=child_kind, parent="100", deps=["101"])
    # A path alone would be ambiguous across providers.
    factory.c.config.projects["lab"] = factory.c.config.projects["other"].model_copy(update={"scm": "gitlab"})
    graph = reader.submit(key)
    tasks = graph["tasks"]
    if child_kind:
        assert (tasks["jira-101"]["project"], tasks["jira-101"]["base"]) == ("other", "release")
        assert tasks["jira-102"]["deps"] == ["jira-101"]
        assert tasks["jira-101"]["deps"] == []
        jira.items = dict(reversed(list(jira.items.items())))
    else:
        assert tasks["jira-100"]["project"] == "demo" and not tasks["jira-100"]["deps"]
    assert all("Acceptance checks" in task["body"] for task in tasks.values())
    assert all("Depends on: #42" in task["body"] for task in tasks.values())
    resumed = factory.tick(graph["feature_id"])
    assert resumed["error_code"] == "ApprovalRequired"
    jira.items["100"]["key"] = "PAY-998"
    assert reader.submit("PAY-998") == resumed
    assert not jira.comments
    assert sum(target.writes for target in factory.c.scms.values()) == len(tasks) + 1


@pytest.mark.parametrize("method", ["explicit-child", "child-first", "epic-first"])
def test_owning_epic_is_resolved_before_any_claim(intake, method):
    reader, jira, factory = intake
    reader.site.max_new_per_run = 1
    jira.add("100", kind="Epic")
    key = jira.add("101", parent="100")
    jira.add("102", parent="100", project="NOPE", ready=False)
    if method == "explicit-child":
        with pytest.raises(StageBlocked) as exc:
            reader.submit(key)
        assert exc.value.code == "RepoMappingMissing"
    else:
        jira.discovery = ["101", "100"] if method == "child-first" else ["100", "101"]
        jira.add("200")
        jira.discovery.append("200")
        result = reader.poll()
        assert [r.get("error_code") for r in result] == ["RepoMappingMissing", None]
        assert result[-1]["key"] == "PAY-200"
    assert factory.store.jira_source(SITE, "101") is None
    assert factory.store.jira_source(SITE, "100") is None
    assert not jira.comments and not any(t.writes for t in factory.c.scms.values())
    jira.items["102"]["fields"]["project"]["key"] = "PAY"
    if method == "explicit-child":
        result = reader.submit(key)
    else:
        result, *_ = reader.poll()
    assert factory.store.jira_source(SITE, "102")["feature_id"] == result["feature_id"]


def test_poll_defers_a_ready_story_under_an_unready_epic(intake):
    reader, jira, factory = intake
    jira.add("100", kind="Epic", ready=False)
    jira.add("101", parent="100")
    jira.discovery = ["101"]
    assert reader.poll() == []
    assert factory.store.features() == []


@pytest.mark.parametrize("problem,code", [
    ("missing", "HierarchyIncomplete"), ("denied", "HierarchyIncomplete"),
    ("malformed", "HierarchyIncomplete"), ("repeated", "HierarchyIncomplete"),
    ("duplicate", "HierarchyIncomplete"), ("empty", "HierarchyIncomplete"),
    ("dependency", "AmbiguousDependency"), ("late-component", "RepoMappingAmbiguous"),
])
@pytest.mark.parametrize("entry", ["submit", "poll"])
def test_transport_blocks_incomplete_and_ambiguous_hierarchy_before_writes(intake, problem, code, entry):
    from oh_factory.config import JiraRoute

    reader, jira, factory = intake
    key = jira.add("100", kind="Epic")
    if problem != "empty":
        jira.add("101", parent="100", components=["42"])
        jira.add("102", parent="100", deps=["400"] if problem == "dependency" else [])
    jira.discovery = ["100"]
    if problem == "missing":
        jira.missing.add("102")
    elif problem == "denied":
        jira.denied.add("102")
    elif problem == "late-component":
        reader.site.routes.append(JiraRoute(project_key="PAY", component_id="43", project="demo"))
        jira.close_components["101"] = ["42", "43"]
    else:
        jira.page_fault = problem
    if entry == "submit":
        with pytest.raises(StageBlocked) as exc:
            reader.submit(key)
        error_code, message = exc.value.code, str(exc.value)
    else:
        result, = reader.poll()
        error_code, message = result["error_code"], result["error"]
    assert error_code == code
    if problem == "missing":
        assert "102" in message
    assert factory.store.features() == []
    assert not factory.store.db.execute("SELECT 1 FROM jira_sources").fetchone()
    assert not jira.comments and not any(t.writes for t in factory.c.scms.values())


def test_stale_feature_save_cannot_erase_jira_drift(intake):
    from oh_factory.feature import FeatureFactory
    from oh_factory.coordinator import Coordinator

    reader, jira, factory = intake
    graph = reader.submit(jira.add("100"))
    fid = graph["feature_id"]
    mirrored = factory.tick(fid)
    stale = factory.store.feature(fid)
    jira.items["100"]["fields"]["description"] = "Changed requirements"
    with pytest.raises(StageBlocked, match="requirements or targets changed"):
        reader.submit("PAY-100")
    stale["status"] = "running"
    factory.store.save_feature(fid, stale)
    reopened = StateStore(factory.store.path)
    try:
        c = Coordinator(factory.c.config, reopened, factory.c.executor_factory, scms=factory.c.scms)
        resumed = FeatureFactory(c)
        assert resumed.tick(fid)["error_code"] == "RequirementsChanged"
        issue = mirrored["tasks"]["jira-100"]["issue"]
        from dataclasses import replace
        tracker = c.scms["demo"]
        tracker.issues[issue] = replace(tracker.issues[issue], labels=("factory:ready",))
        with pytest.raises(StageBlocked) as exc:
            c.submit("demo", issue)
        assert exc.value.code == "RequirementsChanged"
    finally:
        reopened.close()


def test_recovery_cannot_clear_a_newer_block_or_create_first_receipt(intake):
    reader, jira, factory = intake
    key = jira.add("100", kind="Epic")
    jira.add("101", parent="100")
    graph = reader.submit(key)
    fid = graph["feature_id"]
    jira.missing.add("101")
    with pytest.raises(StageBlocked, match="children disagree"):
        reader.submit(key)
    jira.missing.clear()
    jira.before_close = lambda: factory.store.block_jira([fid], "HierarchyIncomplete", "newer observation")
    with pytest.raises(StageBlocked, match="changed during verification"):
        reader.submit(key)
    assert factory.store.feature(fid)["error"] == "newer observation"
    jira.before_close = None
    factory.c.config.projects["demo"].jira_comments = True
    assert reader.submit(key) == graph
    assert not jira.comments and factory.store.jira_receipt(SITE, "100") is None


@pytest.mark.parametrize("interruption", ["none", "lost-response", "before-send"])
def test_explicit_and_polled_receipts_are_at_most_once(intake, interruption):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from oh_factory.coordinator import Coordinator
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import JiraIntake

    reader, jira, factory = intake
    key = jira.add("100")
    jira.discovery = ["100"]
    factory.c.config.projects["demo"].jira_comments = True

    if interruption == "lost-response":
        def lose_response():
            raise StageBlocked("no response", "HierarchyIncomplete")
        jira.after_post = lose_response

    barrier = Barrier(2) if interruption == "none" else None

    def work(poll=False):
        with_store = StateStore(factory.store.path)
        try:
            c = Coordinator(factory.c.config, with_store, factory.c.executor_factory, scms=factory.c.scms)

            def request(method, path, data=None):
                if interruption == "before-send" and method == "POST" and path.endswith("/comment"):
                    raise KeyboardInterrupt
                if barrier and path.startswith("issue/") and "fields=" in path:
                    barrier.wait(5)
                return jira(method, path, data)

            worker = JiraIntake(FeatureFactory(c), reader.site, request)
            return worker.poll() if poll else worker.submit(key)
        finally:
            with_store.close()

    if interruption == "none":
        with ThreadPoolExecutor(max_workers=2) as pool:
            explicit, poll = pool.submit(work), pool.submit(work, True)
            assert explicit.result(timeout=10)["feature_id"] == poll.result(timeout=10)[0]["feature_id"]
    else:
        if interruption == "before-send":
            with pytest.raises(KeyboardInterrupt):
                work()
        else:
            work()
            assert factory.store.jira_receipt(SITE, "100")["status"] == "uncertain"
        work(poll=True)
    assert len(factory.store.features()) == 1
    assert factory.store.db.execute("SELECT count(*) FROM jira_receipts").fetchone()[0] == 1
    receipt = factory.store.jira_receipt(SITE, "100")
    assert receipt["status"] == ("uncertain" if interruption == "before-send" else "sent")
    assert len(jira.comments) == int(interruption != "before-send")


def test_moved_child_blocks_both_saved_roots_without_rebinding(intake):
    reader, jira, factory = intake
    first = jira.add("100", kind="Epic")
    second = jira.add("200", kind="Epic")
    moved = jira.add("101", parent="100")
    jira.add("102", parent="100")
    jira.add("201", parent="200")
    old = reader.submit(first)["feature_id"]
    new = reader.submit(second)["feature_id"]
    jira.items["101"]["fields"]["parent"] = {"id": "200"}
    with pytest.raises(StageBlocked) as exc:
        reader.submit(moved)
    assert exc.value.code == "FeatureConflict"
    assert all(factory.store.feature(fid)["error_code"] == "FeatureConflict" for fid in (old, new))
    assert factory.store.jira_source(SITE, "101")["feature_id"] == old
    assert not jira.comments


@pytest.mark.parametrize("root_writes,child_writes,tracker_writes", [
    (False, True, True), (True, False, False), (True, False, True),
])
def test_only_owner_controls_the_comment_switch(intake, root_writes, child_writes, tracker_writes):
    reader, jira, factory = intake
    cfg = factory.c.config
    cfg.projects["demo"].jira_comments = root_writes
    cfg.projects["other"].jira_comments = child_writes
    cfg.projects["demo"].feature.tracker_writes = tracker_writes
    key = jira.add("100", kind="Epic")
    jira.add("101", parent="100", components=["42"])
    graph = reader.submit(key)
    assert [sid for sid, _ in jira.comments] == (["100"] if root_writes else [])
    factory.tick(graph["feature_id"])
    assert [sid for sid, _ in jira.comments] == (["100"] if root_writes else [])
    assert sum(s.writes for s in factory.c.scms.values()) == 2 * int(tracker_writes)


def test_restarted_with_changed_route_blocks_mirrors(intake):
    from oh_factory.config import JiraRoute
    from oh_factory.coordinator import Coordinator
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import JiraIntake

    reader, jira, factory = intake
    key = jira.add("100", components=["42"])
    graph = reader.submit(key)
    restarted = StateStore(factory.store.path)
    try:
        cfg = factory.c.config.model_copy(deep=True)
        cfg.jira["work"].routes[-1] = JiraRoute(project_key="PAY", component_id="42", project="demo")
        c = Coordinator(cfg, restarted, factory.c.executor_factory, scms=factory.c.scms)
        worker = FeatureFactory(c)
        result = worker.tick(graph["feature_id"])
        assert result["error_code"] == "RequirementsChanged"
        with pytest.raises(StageBlocked, match="requirements or targets changed"):
            JiraIntake(worker, cfg.jira["work"], jira).submit(key)
        assert not any(t.writes for t in factory.c.scms.values())
    finally:
        restarted.close()


def test_jira_credentials_are_scrubbed_from_agents_and_scm(intake, monkeypatch):
    from oh_factory.coordinator import Coordinator
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import JiraIntake

    reader, jira, factory = intake
    email, token = "fixture-sentinel@example.invalid", "fixture-sentinel-token"
    env = {reader.site.email_env: email, reader.site.token_env: token, "UNRELATED_ALIAS": token}
    monkeypatch.setenv("AMBIENT_ALIAS", email)
    c = Coordinator(factory.c.config, factory.store, factory.c.executor_factory, env=env, scms=factory.c.scms)
    for child_env in (c.env, c.agent_env, c.publisher_env):
        assert email not in child_env.values() and token not in child_env.values()
    key = jira.add("100")
    jira.items["100"]["fields"]["description"] = f"unexpected echo: {token}"
    with pytest.raises(StageBlocked) as exc:
        JiraIntake(FeatureFactory(c), reader.site, jira).submit(key)
    assert token not in str(exc.value)
    assert factory.store.features() == [] and not jira.comments


def test_jira_cli_dispatches_against_fixture_transport(intake, monkeypatch, tmp_path, capsys):
    import json

    from oh_factory import cli
    from oh_factory import jira as adapter

    reader, jira, factory = intake
    key = jira.add("100")
    jira.discovery = ["100"]
    cfg = factory.c.config
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    monkeypatch.setattr(adapter, "jira_transport", lambda site, env: jira)
    args = ["--config", str(tmp_path / "fixture.toml"), "--site", "work"]
    assert cli.main(["jira-import", *args, "--key", key]) == 0
    first = json.loads(capsys.readouterr().out)
    assert cli.main(["jira-poll", *args]) == 0
    results = json.loads(capsys.readouterr().out)
    assert results["work"][0]["feature_id"] == first["feature_id"]
    assert len(factory.store.features()) == 1
    cfg.jira["work"].enabled = False
    assert cli.main(["jira-import", *args, "--key", key]) == 2
    assert "live acceptance" in capsys.readouterr().err


@pytest.mark.parametrize("override", [
    {"live_acceptance": ""}, {"origin": "https://user:secret@example.atlassian.net"},
    {"origin": "http://example.atlassian.net"}, {"origin": "https://example.atlassian.net/path"},
    {"token_env": "secret-value"}, {"subtask_type_id": "11"},
    {"routes": [{"project_key": "PAY", "project": "demo"}] * 2},
])
def test_jira_site_configuration_rejects_invalid_bindings(override):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        site_config(**override)


def test_epic_prerequisite_applies_to_unrelated_children(intake):
    reader, jira, _ = intake
    key = jira.add("100", kind="Epic", deps=["101"])
    jira.add("101", parent="100")
    jira.add("102", parent="100")
    tasks = reader.submit(key)["tasks"]
    assert tasks["jira-101"]["deps"] == []
    assert tasks["jira-102"]["deps"] == ["jira-101"]


def test_closing_read_waits_for_the_root_guard(intake, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from oh_factory.config import JiraRoute
    from oh_factory.coordinator import Coordinator
    from oh_factory.feature import FeatureFactory
    from oh_factory.jira import JiraIntake, _feature_id

    reader, jira, factory = intake
    key = jira.add("100", components=["42"])
    reader.site.routes.append(JiraRoute(project_key="PAY", component_id="43", project="demo"))
    fid = _feature_id(SITE, "100")
    waiting = Event()
    flock = fcntl.flock

    def observe_wait(fd, operation):
        if operation == fcntl.LOCK_EX:
            try:
                return flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                waiting.set()
        return flock(fd, operation)

    def submit():
        store = StateStore(factory.store.path)
        try:
            c = Coordinator(factory.c.config, store, factory.c.executor_factory, scms=factory.c.scms)
            return JiraIntake(FeatureFactory(c), reader.site, jira).submit(key)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.store.feature_guard(fid):
            monkeypatch.setattr(fcntl, "flock", observe_wait)
            result = pool.submit(submit)
            assert waiting.wait(5)
            jira.close_components["100"] = ["42", "43"]
        with pytest.raises(StageBlocked) as exc:
            result.result(timeout=5)
        assert exc.value.code == "RepoMappingAmbiguous"
    assert factory.store.features() == []
