"""Feature graph and shared delivery admission; no tracker or provider access."""

import fcntl
import json
import os
import sqlite3
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock

import pytest

from conftest import fixture_command
from test_delivery import FakeSCM, Agents, delivery
from oh_factory.config import AcpProfile
from oh_factory.coordinator import Coordinator
from oh_factory.dependencies import dependency_numbers
from oh_factory.errors import ConfigError, StageBlocked
from oh_factory.executors import AcpExecutor, StageResult
from oh_factory.feature import FeatureFactory, FeatureSpec, identity
from oh_factory.scm import Draft, Issue
from oh_factory.state import StateStore


class DeferredFuture(Future):
    """A real Future whose work runs in-process when its outcome is first collected."""

    def __init__(self, work):
        super().__init__()
        self.work = work

    def settle(self):
        if not self.done():
            try:
                self.set_result(self.work())
            except BaseException as exc:  # Process pool workers store these too.
                self.set_exception(exc)

    def result(self, timeout=None):
        self.settle()
        return super().result(timeout)

    def exception(self, timeout=None):
        self.settle()
        return super().exception(timeout)


class Tracker(FakeSCM):
    def __init__(self, repo="owner/repo"):
        super().__init__()
        self.repo = repo
        self.issues = {}
        self.drafts = {}
        self.writes = 0
        self.crash = False

    def add(self, n, body="Create answer.txt containing 42.", labels=("factory:ready",)):
        self.issues[n] = Issue(n, "Add answer", body, f"https://github.com/{self.repo}/issues/{n}", labels)
        return self.issues[n]

    def find_draft(self, branch, *, recorded=None):
        return self.drafts.get(branch)

    def merge(self, n, base="main", **changes):
        issue = self.issues[n]
        draft = Draft(n + 100, "https://example.invalid/pr", self.repo, self.repo, base,
                      f"factory/issue-{n}", "sha", f"<!-- oh-factory issue: {issue.url} -->",
                      False, False, True)
        self.drafts[draft.branch] = replace(draft, **changes)
        self.issues[n] = replace(issue, open=False)

    def find_issue(self, marker):
        return next((i for i in self.issues.values() if marker in i.body), None)

    def create_issue(self, title, body):
        self.writes += 1
        n = max(self.issues, default=0) + 1
        issue = self.add(n, body, ())
        self.issues[n] = replace(issue, title=title)
        if self.crash:
            self.crash = False
            raise KeyboardInterrupt
        return self.issues[n]


class ParallelAgents:
    """Picklable factory that exercises the real SDK/ACP path inside spawned workers."""
    def factory(self, name, profile, env):
        class Agent:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir=None):
                if name == "planner":
                    with open(env["INTERVAL_LOG"], "a") as f:
                        f.write(json.dumps(["start", os.getpid(), time.monotonic(), str(workspace)]) + "\n")
                    if env.get("WORKER_BARRIER"):
                        deadline = time.monotonic() + 15
                        while True:
                            with open(env["INTERVAL_LOG"]) as f:
                                started = sum(json.loads(line)[0] == "start" for line in f)
                            if started == int(env["WORKER_BARRIER"]):
                                break
                            if time.monotonic() > deadline:
                                raise RuntimeError("independent workers did not overlap")
                            time.sleep(.01)
                    p = AcpProfile(kind="acp", provider="codex", command=fixture_command(), model=model)
                    result = AcpExecutor(name, p, env).run_stage(
                        prompt, workspace, model, on_conversation, persistence_dir)
                    time.sleep(.3)
                    with open(env["INTERVAL_LOG"], "a") as f:
                        f.write(json.dumps(["end", os.getpid(), time.monotonic(), str(workspace)]) + "\n")
                    return result
                if name == "implementer":
                    (workspace / "answer.txt").write_text("42\n")
                on_conversation(name + str(workspace))
                return StageResult(name, "VERDICT: APPROVE", {}, {"model": model})
        return Agent()


@pytest.fixture
def feature(delivery):
    cfg, store, _, agents, c = delivery
    scm = Tracker()
    scm.add(1, "Approved parent", ("factory:approved",))
    scm.add(42)
    scm.add(43)
    c.scms["demo"] = scm
    return cfg, store, scm, agents, c, FeatureFactory(c)


def spec(*tasks):
    return {"project": "demo", "parent": 1, "tasks": list(tasks) or [
        {"key": "a", "repo": "owner/repo", "issue": 42},
        {"key": "b", "repo": "owner/repo", "issue": 43, "depends_on": ["a"]},
    ]}


def test_upstream_parser_import_needs_no_auth_and_captures_every_reference(monkeypatch):
    from oh_factory._vendor import github_client
    monkeypatch.setattr(github_client.GitHubRepository, "__init__", lambda *a, **kw: pytest.fail("construction"))
    assert dependency_numbers("depends ON: #42, #43\nDepends on: #42\ntext #99") == [42, 43]
    for body in ("Depends on: owner/other#42", "Depends on: https://github.com/o/r/issues/42",
                 "Depends on:\nowner/other#42"):
        with pytest.raises(StageBlocked, match="ambiguous"):
            dependency_numbers(body)


@pytest.mark.parametrize("change,code", [
    (lambda s: s["tasks"][0].update(depends_on=["b"]), "DependencyCycle"),
    (lambda s: s["tasks"][0].update(repo="missing/repo"), "RepoMappingMissing"),
    (lambda s: s["tasks"][1].update(depends_on=["42"]), "AmbiguousDependency"),
    (lambda s: s["tasks"][1].update(issue=42), "AmbiguousDependency"),
])
def test_invalid_graph_blocks_before_side_effects(feature, change, code):
    _, store, scm, agents, _, factory = feature
    raw = spec()
    change(raw)
    result = factory.import_spec("f", raw)
    assert result["status"] == "blocked" and result["error_code"] == code
    assert factory.tick("f")["status"] == "blocked"
    assert not agents.calls and not scm.writes
    assert not store.db.execute("SELECT * FROM deliveries").fetchall()


def test_persistent_membership_enforces_direct_and_ordinary_admission(feature):
    cfg, store, scm, agents, c, f = feature
    f.import_spec("f", spec())
    store.close()
    store = StateStore(cfg.state_db)
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True, scms={"demo": scm})
    with pytest.raises(StageBlocked, match="prerequisite"):
        c.submit("demo", 43)
    assert store.delivery("demo:issue-43") is None
    scm.issues[42] = replace(scm.issues[42], labels=())
    assert c.tick("demo") is None
    assert not agents.calls
    scm.issues[1] = replace(scm.issues[1], labels=())
    with pytest.raises(StageBlocked, match="approval"):
        c.submit("demo", 43)
    assert c.tick("demo") is None
    assert FeatureFactory(c).tick("f")["error_code"] == "ApprovalRequired"
    store.close()


@pytest.mark.parametrize("changes", [
    {"base": "release"}, {"head_repo": "fork/repo"}, {"body": "foreign"},
    {"merged": False}, {"branch": "other"}, {"sha": "unreviewed"},
])
def test_merge_gate_preserves_base_and_ownership(feature, changes):
    _, store, scm, agents, c, f = feature
    f.import_spec("f", spec())
    scm.merge(42, **changes)
    store.save_delivery("demo:issue-42", {"reviewed_sha": "sha", "status": "published"})
    with pytest.raises(StageBlocked, match="prerequisite"):
        c.submit("demo", 43)
    assert not agents.calls


def test_closed_issue_never_releases_dependency_and_merge_survives_restart(feature):
    cfg, store, scm, agents, c, f = feature
    f.import_spec("f", spec())
    scm.issues[42] = replace(scm.issues[42], open=False)
    with pytest.raises(StageBlocked, match="prerequisite"):
        c.submit("demo", 43)
    scm.merge(42)
    store.close()
    store = StateStore(cfg.state_db)
    result = Coordinator(cfg, store, agents.factory, skip_preflight=True, scms={"demo": scm}).submit("demo", 43)
    assert result["status"] == "dry-run"
    assert len(agents.calls) == 4
    store.close()


def test_cross_repository_edges_do_not_confuse_duplicate_numbers(feature):
    cfg, store, scm, agents, c, f = feature
    cfg.projects["other"] = cfg.projects["demo"].model_copy(deep=True)
    cfg.projects["other"].repo = "owner/other"
    other = Tracker("owner/other")
    other.add(42)
    c.scms["other"] = other
    raw = spec({"key": "a", "repo": "owner/repo", "issue": 42},
               {"key": "b", "repo": "owner/other", "issue": 42,
                "depends_on": ["github:owner/repo#42"]})
    result = f.import_spec("f", raw)
    assert result["tasks"]["b"]["deps"] == ["a"]
    scm.merge(42)
    assert c.submit("other", 42)["status"] == "dry-run"
    assert store.feature_member("github:owner/repo#42") == ("f", "a")
    assert store.feature_member("github:owner/other#42") == ("f", "b")


def test_bare_dependencies_resolve_in_source_repo(feature):
    cfg, _, scm, _, c, f = feature
    cfg.projects["other"] = cfg.projects["demo"].model_copy(update={"repo": "owner/other"})
    other = Tracker("owner/other")
    other.add(42)
    other.add(43, "Depends on: #42")
    c.scms["other"] = other
    result = f.import_spec("f", spec({"key": "a", "repo": "owner/other", "issue": 43}))
    assert result["tasks"]["a"]["deps"] == ["github:owner/other#42"]
    scm.merge(42)
    with pytest.raises(StageBlocked):
        c.submit("other", 43)
    other.merge(42)
    assert c.submit("other", 43)["status"] == "dry-run"


@pytest.mark.parametrize("existing_issue", [False, True])
def test_scm_manifest_combines_explicit_and_body_dependencies(feature, existing_issue):
    _, _, scm, _, _, factory = feature
    body = "Depends on: #42"
    child = {"key": "b", "repo": "owner/repo", "depends_on": ["a"]}
    if existing_issue:
        scm.add(43, body)
        child["issue"] = 43
    else:
        child.update(title="Follow-up", body=body)
    graph = factory.import_spec("scm", spec(
        {"key": "a", "repo": "owner/repo", "title": "First", "body": "Acceptance criteria"},
        child,
    ))
    assert graph["tasks"]["b"]["deps"] == ["a", "github:owner/repo#42"]


def test_reimport_pre_jira_sqlite_feature(feature, tmp_path):
    cfg, _, scm, agents, _, _ = feature
    # Freeze f3ab934's stored shape independently of the current models and schema.
    child = {"key": "a", "repo": "owner/repo", "issue": 42, "title": "", "body": "", "depends_on": []}
    saved_spec = {"project": "demo", "parent": 1, "title": "", "body": "", "approved": False,
                  "tasks": [child]}
    identity = "github:owner/repo#42"
    graph = {"feature_id": "legacy", "spec": saved_spec, "status": "waiting", "parent": 1,
             "tasks": {"a": {**child, "deps": [], "status": "waiting", "identity": identity,
                             "project": "demo", "base": "main", "error_code": "ApprovalRequired"}}}
    path = tmp_path / "pre-jira.db"
    db = sqlite3.connect(path)
    with db:
        db.execute("CREATE TABLE features (feature_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("CREATE TABLE feature_members (identity TEXT PRIMARY KEY, "
                   "feature_id TEXT NOT NULL, task_key TEXT NOT NULL)")
        db.execute("INSERT INTO features VALUES (?, ?)", ("legacy", json.dumps(graph)))
        db.execute("INSERT INTO feature_members VALUES (?, ?, ?)", (identity, "legacy", "a"))
    db.close()

    store = StateStore(path)
    try:
        factory = FeatureFactory(Coordinator(cfg, store, agents.factory, scms={"demo": scm}))
        raw = spec({"key": "a", "repo": "owner/repo", "issue": 42})
        restored = factory.import_spec("legacy", raw)
        assert restored["status"] == "waiting"
        assert restored["tasks"]["a"]["error_code"] == "ApprovalRequired"
        current_spec = FeatureSpec.model_validate(raw).model_dump()
        store.save_feature("legacy", {**restored, "spec": current_spec})
        assert store.feature_member(identity) == ("legacy", "a")
        with pytest.raises(ConfigError, match="immutable spec"):
            factory.import_spec("legacy", {**raw, "approved": True})
        assert not scm.writes and not agents.calls
    finally:
        store.close()


def test_approval_revocation_blocks_publication(feature):
    cfg, store, scm, agents, c, f = feature
    f.import_spec("f", spec({"key": "a", "repo": "owner/repo", "issue": 42}))
    cfg.projects["demo"].publication = "enabled"
    agents.hooks["diff_reviewer"] = lambda w: scm.issues.update({1: replace(scm.issues[1], labels=())})
    result = c.submit("demo", 42)
    assert result["status"] == "blocked" and result["error_code"] == "ApprovalRequired"
    assert scm.pushes == 0


def test_parent_and_child_changed_requirements_block(feature):
    _, _, scm, _, c, f = feature
    f.import_spec("f", spec())
    scm.issues[42] = replace(scm.issues[42], body="Different requirements")
    with pytest.raises(StageBlocked, match="requirements changed"):
        c.submit("demo", 42)
    scm.issues[1] = replace(scm.issues[1], body="Different parent")
    assert f.tick("f")["error_code"] == "RequirementsChanged"


def test_spec_approval_is_explicit_policy(feature):
    cfg, _, scm, _, c, f = feature
    cfg.projects["demo"].feature.approval = "approved-spec"
    raw = spec({"key": "a", "repo": "owner/repo", "issue": 42})
    f.import_spec("unapproved", raw)
    with pytest.raises(StageBlocked, match="spec has not"):
        c.submit("demo", 42)
    # A new independent task can use an explicitly approved upstream spec.
    raw["tasks"][0]["issue"] = 43
    raw.update(approved=True, parent=None)
    f.import_spec("approved", raw)
    assert c.submit("demo", 43)["status"] == "dry-run"


def test_opt_in_creation_and_crash_reconcile(feature):
    cfg, store, scm, _, c, f = feature
    raw = spec({"key": "a", "repo": "owner/repo", "title": "Child", "body": "Acceptance checks"})
    f.import_spec("f", raw)
    assert f.tick("f")["error_code"] == "TrackerWritesDisabled"
    assert scm.writes == 0
    cfg.projects["demo"].feature.tracker_writes = True
    scm.crash = True
    with pytest.raises(KeyboardInterrupt):
        f.tick("f")
    assert scm.writes == 1
    orphan = scm.issues[max(scm.issues)]
    scm.issues[orphan.number] = replace(orphan, labels=("factory:ready",))
    with pytest.raises(StageBlocked, match="reconciliation"):
        c.submit("demo", orphan.number)
    result = f.tick("f")
    assert scm.writes == 1
    assert store.feature_member(identity(cfg.projects["demo"], orphan.number)) == ("f", "a")
    assert result["tasks"]["a"]["issue"] == orphan.number


def test_new_parent_waits_for_maintainer_approval(feature):
    cfg, _, scm, _, _, f = feature
    cfg.projects["demo"].feature.tracker_writes = True
    raw = spec({"key": "a", "repo": "owner/repo", "issue": 42})
    raw.update(parent=None, title="Feature", body="Upstream spec")
    f.import_spec("f", raw)
    result = f.tick("f")
    assert result["error_code"] == "ApprovalRequired"
    assert scm.writes == 1 and result["parent"] in scm.issues
    assert f.tick("f")["parent"] == result["parent"] and scm.writes == 1


def test_import_is_immutable_and_membership_cannot_overlap(feature):
    _, _, _, _, _, f = feature
    raw = spec()
    assert f.import_spec("f", raw) == f.import_spec("f", raw)
    raw["approved"] = True
    with pytest.raises(ConfigError, match="immutable"):
        f.import_spec("f", raw)
    with pytest.raises(StageBlocked, match="another feature"):
        f.import_spec("g", spec())


def test_shared_capacity_reserves_actual_targets_and_all_feature_runs(feature):
    cfg, store, _, _, _, _ = feature
    def reserve(i, project, feature_id):
        return store.claim(str(i), str(i), 60, project=project, global_limit=4,
                           project_limit=1 if project == "small" else 4,
                           feature_id=feature_id, feature_limit=4)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda i: reserve(i, "small", f"feature-{i % 2}"), range(4)))
    assert sum(results) == 1
    assert reserve(4, "large", "feature-other")
    assert reserve(5, "large", "feature-other")
    assert reserve(6, "large", "feature-other")
    assert not reserve(7, "third", "feature-new")  # aggregate global cap
    winner = results.index(True)
    store.release(str(winner), "foreign-owner")
    assert not reserve(8, "small", "feature-new")
    store.release(str(winner), str(winner))
    assert reserve(8, "small", "feature-new")


def test_feature_and_expired_capacity_limits(feature):
    _, store, _, _, _, _ = feature
    options = dict(project="demo", global_limit=4, project_limit=4, feature_id="f", feature_limit=1)
    assert store.claim("a", "owner", 60, **options)
    assert not store.claim("b", "other", 60, **options)
    with store.db:
        store.db.execute("UPDATE leases SET expires=0 WHERE job_id='a'")
    assert store.claim("b", "other", 60, **options)


def _exit_during_planner(workspace):
    # The first worker exits before reporting its effective model.
    marker = workspace.parent / "interrupted-planner"
    if not marker.exists():
        marker.write_text(str(os.getpid()))
        os._exit(42)


def test_feature_retries_dead_worker_but_preserves_unknown_author(feature):
    cfg, store, _, agents, _, factory = feature
    agents.hooks["planner"] = _exit_during_planner
    factory.import_spec("f", spec({"key": "a", "repo": "owner/repo", "issue": 42}))

    interrupted = factory.tick("f")
    assert interrupted["status"] == "waiting"
    assert interrupted["tasks"]["a"]["error_code"] == "BrokenProcessPool"
    job_id = "demo:issue-42"
    assert store.stages(job_id)[0].status == "running"
    assert store.delivery(job_id).get("draft_number") is None

    restarted = Coordinator(cfg, StateStore(cfg.state_db), agents.factory,
                            skip_preflight=True, scms=factory.c.scms)
    from conftest import reconcile_delivery
    reconcile_delivery((cfg, restarted.store, factory.c.scms['demo'], agents, restarted), job_id)
    try:
        resumed = FeatureFactory(restarted).tick("f")
        assert resumed["tasks"]["a"]["status"] == "blocked", resumed
        saved = store.delivery(job_id)
        assert saved["error_code"] == "ModelIdentityMissing"
        planner = store.stages(job_id)[0]
        assert planner.status == "completed" and planner.attempts == 2
        assert store.contributing_models(job_id, "planner") == [None, "plan-model"]
        assert not saved.get("draft_number")
        assert (Path(saved["workspace"]).parent / "interrupted-planner").exists()
    finally:
        restarted.store.close()


def test_spawned_workers_run_independently_with_fixture_acp(feature, tmp_path):
    cfg, store, scm, _, c, _ = feature
    cfg.projects["demo"].max_active = 2
    c.executor_factory = ParallelAgents().factory
    c.publisher_env.update(INTERVAL_LOG=str(tmp_path / "intervals"), FAKE_ACP_LOG=str(tmp_path / "acp"),
                           WORKER_BARRIER="2",
                           PUBLISHER_SECRET="not-a-real-publisher-token")
    f = FeatureFactory(c)
    f.import_spec("f", spec({"key": "a", "repo": "owner/repo", "issue": 42},
                            {"key": "b", "repo": "owner/repo", "issue": 43}))
    result = f.tick("f")
    assert [t["status"] for t in result["tasks"].values()] == ["dry-run", "dry-run"], result
    rows = [json.loads(l) for l in (tmp_path / "intervals").read_text().splitlines()]
    starts, ends = [r for r in rows if r[0] == "start"], [r for r in rows if r[0] == "end"]
    assert len({r[1] for r in starts}) == len({r[3] for r in starts}) == 2
    assert max(r[2] for r in starts) < min(r[2] for r in ends)
    logs = [json.loads(l) for l in (tmp_path / "acp").read_text().splitlines()]
    assert len([r for r in logs if r.get("method") == "session/prompt"]) == 2
    assert not any(r.get("publisher_present") for r in logs)
    assert all(store.delivery(f"demo:issue-{n}")["status"] == "dry-run" for n in (42, 43))


def test_overlapping_feature_pools_share_target_and_global_limits(feature, tmp_path):
    cfg, store, scm, _, c, f = feature
    cfg.max_active = 2
    cfg.projects["demo"].max_active = 1
    cfg.projects["demo"].feature.max_active = 4
    cfg.projects["other"] = cfg.projects["demo"].model_copy(deep=True)
    cfg.projects["other"].repo = "owner/other"
    other = Tracker("owner/other")
    other.add(42)
    other.add(43)
    c.scms["other"] = other
    c.executor_factory = ParallelAgents().factory
    c.publisher_env.update(INTERVAL_LOG=str(tmp_path / "intervals"), FAKE_ACP_LOG=str(tmp_path / "acp"))
    for number, fid in [(42, "f1"), (43, "f2")]:
        f.import_spec(fid, spec({"key": "a", "repo": "owner/repo", "issue": number},
                               {"key": "b", "repo": "owner/other", "issue": number}))
    def advance(fid):
        s = StateStore(cfg.state_db)
        try:
            cc = Coordinator(cfg, s, c.executor_factory, c.publisher_env, True, c.scms)
            return FeatureFactory(cc).tick(fid)
        finally:
            s.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(advance, ["f1", "f2"]))
    assert all(r["status"] == "waiting" for r in results)
    records = [json.loads(l) for l in (tmp_path / "intervals").read_text().splitlines()]
    assert len([r for r in records if r[0] == "start"]) >= 2
    projects = {}
    for name in ("demo", "other"):
        for n in (42, 43):
            saved = store.delivery(f"{name}:issue-{n}")
            if saved:
                assert saved["status"] == "dry-run"
                projects[saved["workspace"]] = name
    active = {"demo": 0, "other": 0}
    for event, _, _, workspace in sorted(records, key=lambda r: r[2]):
        active[projects[workspace]] += 1 if event == "start" else -1
        assert sum(active.values()) <= 2
        assert all(0 <= count <= 1 for count in active.values())


def test_invalid_sibling_still_enrolls_all_mapped_children(feature):
    _, store, _, agents, c, f = feature
    raw = spec({"key": "missing", "repo": "missing/repo", "issue": 99},
               {"key": "known", "repo": "owner/repo", "issue": 42})
    assert f.import_spec("f", raw)["status"] == "blocked"
    assert store.feature_member("github:owner/repo#42") == ("f", "known")
    with pytest.raises(StageBlocked, match="mapping"):
        c.submit("demo", 42)
    assert not agents.calls


def test_duplicate_keys_enroll_every_child_and_block_delivery_after_restart(feature):
    cfg, store, scm, agents, _, f = feature
    scm.add(44)
    scm.issues[1] = replace(scm.issues[1], labels=())
    raw = spec({"key": "a", "repo": "owner/repo", "issue": 42},
               {"key": "a", "repo": "owner/repo", "issue": 43},
               {"key": "b", "repo": "owner/repo", "issue": 44})
    result = f.import_spec("f", raw)
    assert result["status"] == "blocked" and result["error_code"] == "AmbiguousDependency"
    assert len(result["tasks"]) == 3
    assert f.import_spec("f", raw) == result
    store.close()
    store = StateStore(cfg.state_db)
    try:
        c = Coordinator(cfg, store, agents.factory, skip_preflight=True, scms={"demo": scm})
        for number in (42, 43, 44):
            member = store.feature_member(f"github:owner/repo#{number}")
            assert member is not None and member[0] == "f"
            assert store.feature("f")["tasks"][member[1]]["issue"] == number
            with pytest.raises(StageBlocked, match="duplicate task keys"):
                c.submit("demo", number)
        assert c.tick("demo") is None
        assert FeatureFactory(c).tick("f")["status"] == "blocked"
        assert not agents.calls and not scm.writes
        assert not store.db.execute("SELECT * FROM deliveries").fetchall()
    finally:
        store.close()


@pytest.mark.parametrize("field", ["title", "body"])
@pytest.mark.parametrize("previously_completed", [False, True])
def test_changed_merged_child_blocks_completion_after_restart(feature, field, previously_completed):
    cfg, store, scm, agents, _, f = feature
    f.import_spec("f", spec())
    scm.merge(42)
    scm.merge(43)
    if previously_completed:
        assert f.tick("f")["status"] == "completed"
    scm.issues[43] = replace(scm.issues[43], open=True, **{field: "New requirements"})
    store.close()
    store = StateStore(cfg.state_db)
    try:
        c = Coordinator(cfg, store, agents.factory, skip_preflight=True, scms={"demo": scm})
        result = FeatureFactory(c).tick("f")
        assert result["status"] == "blocked" and result["error_code"] == "RequirementsChanged"
        assert store.feature("f")["status"] == "blocked"
        assert not agents.calls
    finally:
        store.close()


@pytest.mark.parametrize("edge", ["internal", "cross-feature", "ordinary"])
def test_changed_merged_prerequisite_never_releases_dependents(feature, edge):
    _, store, scm, agents, c, f = feature
    if edge == "internal":
        f.import_spec("f", spec())
    else:
        f.import_spec("f", spec({"key": "a", "repo": "owner/repo", "issue": 42}))
        if edge == "cross-feature":
            f.import_spec("g", spec({"key": "b", "repo": "owner/repo", "issue": 43,
                                     "depends_on": ["github:owner/repo#42"]}))
        else:
            scm.issues[43] = replace(scm.issues[43], body="Checks\nDepends on: #42")
    scm.merge(42)
    scm.issues[42] = replace(scm.issues[42], body="Changed prerequisite requirements")
    with pytest.raises(StageBlocked, match="requirements changed") as error:
        c.submit("demo", 43)
    assert error.value.code == "RequirementsChanged"
    assert c.tick("demo") is None
    if edge != "ordinary":
        result = f.tick("g" if edge == "cross-feature" else "f")
        assert result["status"] != "completed"
        task = result["tasks"]["b"]
        assert (task.get("error_code") or result.get("error_code")) == "RequirementsChanged"
    assert not agents.calls and store.delivery("demo:issue-43") is None


def test_changed_merged_prerequisite_blocks_publication(feature):
    cfg, _, scm, agents, c, f = feature
    cfg.projects["demo"].publication = "enabled"
    f.import_spec("f", spec())
    scm.merge(42)
    agents.hooks["diff_reviewer"] = lambda w: scm.issues.update({
        42: replace(scm.issues[42], body="New prerequisite requirements"),
    })
    result = c.submit("demo", 43)
    assert result["status"] == "blocked" and result["error_code"] == "RequirementsChanged"
    assert scm.pushes == 0 and scm.creates == 0


def test_ordinary_polling_releases_after_merge(feature):
    _, store, scm, _, c, f = feature
    f.import_spec("f", spec())
    scm.issues[42] = replace(scm.issues[42], open=False)
    assert c.tick("demo") is None
    scm.merge(42)
    assert c.tick("demo")["job_id"] == "demo:issue-43"
    assert store.delivery("demo:issue-43")["status"] == "dry-run"


def test_completed_feature_requires_every_child_merge(feature):
    _, _, scm, _, _, f = feature
    f.import_spec("f", spec())
    scm.merge(42)
    scm.merge(43, base="release")
    assert f.tick("f")["status"] == "waiting"
    scm.merge(43)
    result = f.tick("f")
    assert result["status"] == "completed"
    assert all(t.get("error_code") is None for t in result["tasks"].values())


def test_cross_feature_cycle_blocks_both_admission_paths(feature):
    _, _, _, agents, c, f = feature
    f.import_spec("f1", spec({"key": "a", "repo": "owner/repo", "issue": 42,
                              "depends_on": ["github:owner/repo#43"]}))
    second = f.import_spec("f2", spec({"key": "b", "repo": "owner/repo", "issue": 43,
                                       "depends_on": ["github:owner/repo#42"]}))
    assert second["status"] == "blocked" and second["error_code"] == "DependencyCycle"
    with pytest.raises(StageBlocked, match="cycle"):
        c.submit("demo", 42)
    assert c.tick("demo") is None
    assert f.tick("f1")["error_code"] == "DependencyCycle"
    assert not agents.calls


def test_new_child_named_parent_has_a_distinct_creation_marker(feature):
    cfg, _, scm, _, _, f = feature
    cfg.projects["demo"].feature.tracker_writes = True
    raw = spec({"key": "parent", "repo": "owner/repo", "title": "Child", "body": "Checks"})
    raw.update(parent=None, title="Parent", body="Approved upstream spec")
    f.import_spec("f", raw)
    result = f.tick("f")
    assert result["parent"] != result["tasks"]["parent"]["issue"]
    assert scm.writes == 2


@pytest.mark.parametrize("boundary,expected_pushes", [("remote_head", 0), ("push", 1)])
def test_publication_rechecks_approval_after_scm_calls(feature, monkeypatch, boundary, expected_pushes):
    cfg, _, scm, _, c, f = feature
    f.import_spec("f", spec({"key": "a", "repo": "owner/repo", "issue": 42}))
    cfg.projects["demo"].publication = "enabled"
    original = getattr(scm, boundary)
    def revoke(*args):
        result = original(*args)
        scm.issues[1] = replace(scm.issues[1], labels=())
        return result
    monkeypatch.setattr(scm, boundary, revoke)
    result = c.submit("demo", 42)
    assert result["error_code"] == "ApprovalRequired"
    assert scm.pushes == expected_pushes and scm.creates == 0


def test_crash_reconciliation_rejects_changed_tracker_object(feature):
    cfg, store, scm, _, _, f = feature
    cfg.projects["demo"].feature.tracker_writes = True
    f.import_spec("f", spec({"key": "a", "repo": "owner/repo", "title": "Child", "body": "Checks"}))
    scm.crash = True
    with pytest.raises(KeyboardInterrupt):
        f.tick("f")
    number = max(scm.issues)
    scm.issues[number] = replace(scm.issues[number], title="Different scope")
    result = f.tick("f")
    assert result["status"] == "blocked" and result["error_code"] == "RequirementsChanged"
    assert scm.writes == 1 and store.delivery(f"demo:issue-{number}") is None


def test_removed_parent_project_mapping_persists_blocked_status(feature):
    cfg, store, _, _, _, f = feature
    f.import_spec("f", spec())
    del cfg.projects["demo"]
    assert f.tick("f")["error_code"] == "RepoMappingMissing"
    assert store.feature("f")["status"] == "blocked"


@pytest.mark.parametrize("previously_blocked", [False, True])
def test_unprepared_merge_request_recovers_on_next_tick_after_restart(feature, monkeypatch, previously_blocked):
    cfg, store, scm, agents, c, factory = feature
    factory.import_spec("f", spec({"key": "a", "repo": "owner/repo", "issue": 42}))
    def unprepared(branch):
        raise StageBlocked("merge request head is still being prepared", "MRNotReady")
    monkeypatch.setattr(scm, "find_draft", unprepared)
    waiting = factory.tick("f")
    assert waiting["status"] == "waiting" and waiting["error_code"] == "MRNotReady"
    if previously_blocked:
        waiting["status"] = "blocked"  # Persisted by the previous scheduler version.
        store.save_feature("f", waiting)
    scm.merge(42)
    reads = []
    def prepared(branch):
        reads.append(branch)
        return scm.drafts.get(branch)
    monkeypatch.setattr(scm, "find_draft", prepared)
    restarted_store = StateStore(store.path)
    try:
        restarted = Coordinator(cfg, restarted_store, agents.factory, env=c.publisher_env,
                                skip_preflight=True, scms={"demo": scm})
        recovered = FeatureFactory(restarted).tick("f")
        assert reads == ["factory/issue-42"]
        assert recovered["status"] == "completed"
        assert recovered["error_code"] is None
        assert recovered["tasks"]["a"]["status"] == "merged"
    finally:
        restarted_store.close()


class RepairTracker(Tracker):
    """Keep fake branch and PR reads coherent across a repair push."""
    def find_draft(self, branch, *, recorded=None):
        return self.draft if self.draft and self.draft.branch == branch else super().find_draft(branch)


def write_repair(workspace):
    (workspace / "repair.txt").write_text("validated")


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize("later_published", [False, True])
@pytest.mark.parametrize("dispatch_crash", [False, True])
def test_published_polling_does_not_starve_later_children_after_restart(
        feature, monkeypatch, provider, later_published, dispatch_crash):
    from oh_factory.feedback import Finding

    cfg, store, original, agents, c, factory = feature
    cfg.max_active = 1
    project = cfg.projects["demo"]
    project.scm, project.publication = provider, "enabled"
    project.feedback.review_bots = {"qodo[bot]": 42}
    scm = RepairTracker()
    scm.issues = original.issues
    scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
    scm.repo_aliases = {project.repo, scm.canonical_repo}
    c.scms["demo"] = scm
    factory.import_spec("fair", spec(
        {"key": "a", "repo": "owner/repo", "issue": 42},
        {"key": "b", "repo": "owner/repo", "issue": 43}))
    # A's worker below represents a recurring published poll with no feedback.
    store.save_delivery("demo:issue-42", {"status": "published", "destination": scm.canonical_repo})
    old = None
    if later_published:
        old = c.submit("demo", 43)
        assert old["status"] == "published"
        scm.findings = [Finding(project.repo, scm.draft.number, scm.draft.sha, "pr-agent",
                                "later-review", "Missing validation", "qodo[bot]", 42, True)]
        agents.hooks["implementer"] = write_repair

    dispatched = []

    class DeferredPool:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def submit(self, fn, *args):
            number = args[3]
            dispatched.append(number)
            if dispatch_crash and len(dispatched) == 1:
                raise KeyboardInterrupt

            # Keep the reservation until results are collected, like a busy worker.
            return DeferredFuture(lambda: {"status": "published"} if number == 42 else fn(*args))

    monkeypatch.setattr("oh_factory.feature.ProcessPoolExecutor", DeferredPool)
    if dispatch_crash:
        with pytest.raises(KeyboardInterrupt):
            factory.tick("fair")
    else:
        first = factory.tick("fair")
        assert first["tasks"]["b"]["error_code"] == "CapacityUnavailable"
    assert dispatched == [42]
    assert store.feature("fair")["last_dispatched"] == "a"
    store.close()

    restarted_store = StateStore(cfg.state_db)
    try:
        restarted = Coordinator(cfg, restarted_store, agents.factory, skip_preflight=True,
                                scms={"demo": scm})
        factory = FeatureFactory(restarted)
        second = factory.tick("fair")
        assert dispatched == [42, 43]
        assert second["tasks"]["b"]["status"] == "published", second
        saved = restarted_store.delivery("demo:issue-43")
        assert saved["checks"]["sha"] == saved["reviewed_sha"]
        assert restarted_store.stages("demo:issue-43")[-1].input_sha == saved["reviewed_sha"]
        if later_published:
            assert saved["reviewed_sha"] != old["reviewed_sha"]
            assert saved["branch"] == old["branch"]
            assert saved["draft_number"] == old["draft_number"]
            assert len(saved["repairs"]) == 1
        factory.tick("fair")
        assert dispatched == [42, 43, 42]
    finally:
        restarted_store.close()


def test_feature_worker_reenters_a_published_child_through_shared_feedback(feature):
    from oh_factory.feedback import Finding
    cfg, store, original, agents, c, f = feature
    scm = RepairTracker()
    scm.issues = original.issues
    c.scms["demo"] = scm
    cfg.projects["demo"].publication = "enabled"
    cfg.projects["demo"].feedback.review_bots = {"qodo[bot]": 42}
    f.import_spec("feedback", spec({"key": "a", "repo": "owner/repo", "issue": 42}))
    old = c.submit("demo", 42)
    assert old["status"] == "published"
    scm.findings = [Finding("owner/repo", scm.draft.number, scm.draft.sha, "pr-agent", "review-1",
                           "Missing validation", "qodo[bot]", 42, True)]
    agents.hooks["implementer"] = write_repair
    result = f.tick("feedback")
    assert result["tasks"]["a"]["status"] == "published", result
    repaired = store.delivery("demo:issue-42")
    assert repaired["reviewed_sha"] != old["reviewed_sha"]
    assert repaired["draft_number"] == old["draft_number"]
    assert len(repaired["repairs"]) == 1
    assert repaired["checks"]["sha"] == repaired["reviewed_sha"]


@pytest.mark.parametrize("revocation,code", [("approval", "ApprovalRequired"), ("dependency", "DependencyPending")])
def test_published_feedback_cannot_bypass_feature_admission(feature, revocation, code):
    from oh_factory.feedback import Finding
    cfg, store, original, agents, c, f = feature
    scm = RepairTracker()
    scm.issues = original.issues
    c.scms["demo"] = scm
    cfg.projects["demo"].publication = "enabled"
    cfg.projects["demo"].feedback.review_bots = {"qodo[bot]": 42}
    f.import_spec("feedback", spec())
    scm.merge(42)
    old = c.submit("demo", 43)
    assert old["status"] == "published"
    scm.findings = [Finding("owner/repo", scm.draft.number, scm.draft.sha, "pr-agent", "review-1",
                           "Missing validation", "qodo[bot]", 42, True)]
    calls = list(agents.calls)
    if revocation == "approval":
        scm.issues[1] = replace(scm.issues[1], labels=())
    else:
        scm.merge(42, base="other")
    with pytest.raises(StageBlocked) as error:
        c.submit("demo", 43)
    assert error.value.code == code
    assert agents.calls == calls and scm.pushes == 1
    assert store.delivery(old["job_id"])["reviewed_sha"] == old["reviewed_sha"]


@pytest.mark.parametrize("legacy", [False, True])
def test_feature_worker_reconciles_unprepared_publication_on_next_tick(feature, monkeypatch, legacy):
    cfg, store, scm, agents, c, factory = feature
    cfg.projects["demo"].publication = "enabled"
    monkeypatch.setattr("oh_factory.feature.ProcessPoolExecutor",
                        lambda max_workers, mp_context: ThreadPoolExecutor(max_workers=max_workers))
    original_publish = scm.publish
    first = [True]
    def publish(*args, **kwargs):
        draft = original_publish(*args, **kwargs)
        branch = args[2]
        scm.drafts[branch] = draft
        if first[0]:
            first[0] = False
            raise StageBlocked("preparing merge request", "MRNotReady")
        return draft
    monkeypatch.setattr(scm, "publish", publish)
    factory.import_spec("f", spec({"key": "a", "repo": "owner/repo", "issue": 42}))
    waiting = factory.tick("f")
    saved = store.delivery("demo:issue-42")
    assert saved["status"] == "waiting" and saved["error_code"] == "MRNotReady"
    assert waiting["status"] == "waiting"
    if legacy:
        saved["status"] = "blocked"
        saved.pop("reviewed_sha")
        store.save_delivery("demo:issue-42", saved)
    resumed = factory.tick("f")
    assert resumed["tasks"]["a"]["status"] == "published"
    assert store.delivery("demo:issue-42")["status"] == "published"
    assert len(agents.calls) == 4 and scm.pushes == scm.creates == 1


def commit_requirements_block(database, feature_id):
    # An independent writer commits while the worker holds an older graph.
    writer = StateStore(database)
    try:
        graph = writer.feature(feature_id)
        graph.update(status="blocked", error_code="RequirementsChanged", error="Jira membership changed")
        writer.save_feature(feature_id, graph)
    finally:
        writer.close()


def test_drift_during_empty_marker_lookup_blocks_mirror(feature, monkeypatch):
    cfg, store, scm, agents, _, factory = feature
    cfg.projects["demo"].feature.tracker_writes = True
    factory.import_spec("f", spec({"key": "a", "repo": "owner/repo", "title": "Child", "body": "Checks"}))
    find_issue = scm.find_issue

    def find_then_block(marker):
        found = find_issue(marker)
        assert found is None
        # Inject the durable read result directly. A real importer would wait
        # for the feature lock held by this lookup once serialization is added.
        with sqlite3.connect(store.path) as writer:
            writer.execute(
                "UPDATE features SET data=json_set(data, '$.status', 'blocked',"
                " '$.error_code', 'RequirementsChanged', '$.error', 'Jira membership changed')"
                " WHERE feature_id='f'"
            )
        return found

    monkeypatch.setattr(scm, "find_issue", find_then_block)
    result = factory.tick("f")
    assert scm.writes == 0
    assert not agents.calls
    assert result["error_code"] == "RequirementsChanged"


@pytest.mark.parametrize("block_owner", ["delivery", "prerequisite"])
def test_drift_during_publication_intent_save_blocks_push(feature, monkeypatch, block_owner):
    cfg, store, scm, _, coordinator, factory = feature
    cfg.projects["demo"].publication = "enabled"
    target = {"key": "a", "repo": "owner/repo", "issue": 42}
    if block_owner == "prerequisite":
        factory.import_spec("prerequisite", spec({"key": "b", "repo": "owner/repo", "issue": 43}))
        scm.merge(43)
        target["depends_on"] = ["github:owner/repo#43"]
    factory.import_spec("delivery", spec(target))
    save_delivery = store.save_delivery
    blocked = False

    def save_then_block(job_id, data, **kwargs):
        nonlocal blocked
        save_delivery(job_id, data, **kwargs)
        if not blocked and data.get("publication_intent"):
            commit_requirements_block(store.path, block_owner)
            blocked = True

    monkeypatch.setattr(store, "save_delivery", save_then_block)
    result = coordinator.submit("demo", 42)
    assert blocked
    assert scm.pushes == 0
    assert scm.creates == 0
    assert result["error_code"] == "RequirementsChanged"

    assert store.delivery("demo:issue-42")["publication_intent"]


def test_scheduler_takeover_during_create_reconciles_one_mirror(feature, monkeypatch):
    cfg, store, scm, agents, _, factory = feature
    cfg.projects["demo"].feature.tracker_writes = True
    factory.import_spec("f", spec({"key": "a", "repo": "owner/repo", "title": "Child", "body": "Checks"}))
    first_creating, takeover_at_write = Event(), Event()
    provider_lock = Lock()
    create, flock = scm.create_issue, fcntl.flock

    def create_issue(title, body):
        if first_creating.is_set():
            takeover_at_write.set()
        else:
            first_creating.set()
            assert takeover_at_write.wait(10), "replacement never reached the write boundary"
        with provider_lock:
            return create(title, body)

    def observed_flock(fd, operation):
        # Release the in-flight create when the replacement attempts the guard.
        if first_creating.is_set() and operation & fcntl.LOCK_EX:
            takeover_at_write.set()
        return flock(fd, operation)

    def tick():
        worker_store = StateStore(store.path)
        try:
            coordinator = Coordinator(cfg, worker_store, agents.factory, scms={"demo": scm})
            return FeatureFactory(coordinator).tick("f")
        finally:
            worker_store.close()

    monkeypatch.setattr(scm, "create_issue", create_issue)
    monkeypatch.setattr(fcntl, "flock", observed_flock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        original = pool.submit(tick)
        assert first_creating.wait(10)
        with store.db:
            assert store.db.execute(
                "UPDATE leases SET expires=0 WHERE job_id='feature:f:scheduler'"
            ).rowcount == 1
        replacement = pool.submit(tick)
        try:
            original.result(timeout=15)
        except StageBlocked as exc:
            assert exc.code == "LeaseLost"
        replacement.result(timeout=15)

    assert scm.writes == 1
    task = store.feature("f")["tasks"]["a"]
    assert factory.tick("f")["tasks"]["a"]["issue"] == task["issue"]
    assert task["issue"] in scm.issues
    assert store.feature_member(task["identity"]) == ("f", "a")
    assert scm.writes == 1
    assert not agents.calls


def test_first_prerequisite_membership_waits_for_push(feature, monkeypatch):
    cfg, store, scm, agents, coordinator, factory = feature
    cfg.projects["demo"].publication = "enabled"
    ref = coordinator.issue_identity("demo", 43)
    factory.import_spec("delivery", spec(
        {"key": "a", "repo": "owner/repo", "issue": 42, "depends_on": [ref]}))
    scm.merge(43)
    assert store.feature_member(ref) is None

    pushing, writer_at_boundary = Event(), Event()
    committed_during_push = []
    push = scm.push
    flock = fcntl.flock

    def observe_contention(fd, operation):
        if pushing.is_set() and operation == fcntl.LOCK_EX:
            try:
                return flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                writer_at_boundary.set()
        return flock(fd, operation)

    def push_with_enrollment(*args):
        pushing.set()
        assert writer_at_boundary.wait(10)
        committed_during_push.append(store.feature_member(ref))
        return push(*args)

    def enroll():
        assert pushing.wait(15)
        writer = StateStore(store.path)
        try:
            other = Coordinator(cfg, writer, agents.factory, scms={"demo": scm})
            graph = FeatureFactory(other).import_spec("late-owner", spec(
                {"key": "b", "repo": "owner/repo", "issue": 43},
                {"key": "invalid", "repo": "unmapped/repo", "issue": 1}))
            assert graph["error_code"] == "RepoMappingMissing"
        finally:
            writer_at_boundary.set()
            writer.close()

    monkeypatch.setattr(fcntl, "flock", observe_contention)
    monkeypatch.setattr(scm, "push", push_with_enrollment)
    with ThreadPoolExecutor(max_workers=1) as pool:
        registration = pool.submit(enroll)
        coordinator.submit("demo", 42)
        registration.result(timeout=15)
    assert scm.pushes == 1
    assert committed_during_push == [None]
    assert store.feature_member(ref) == ("late-owner", "b")


@pytest.fixture
def unbound_mirror(feature):
    cfg, store, scm, agents, _, factory = feature
    cfg.projects["demo"].feature.tracker_writes = True
    factory.import_spec("f", spec({"key": "a", "repo": "owner/repo",
                                   "title": "Child", "body": "Acceptance checks"}))
    return feature


def test_confirmed_mirror_rejection_allows_one_fresh_attempt(unbound_mirror, monkeypatch):
    _, _, scm, _, _, factory = unbound_mirror
    with monkeypatch.context() as patch:
        def reject(title, body):
            raise StageBlocked("create was rejected (422)", "MirrorCreateRejected")
        patch.setattr(scm, "create_issue", reject)
        assert factory.tick("f")["error_code"] == "MirrorCreateRejected"
    resumed = factory.tick("f")
    assert scm.writes == 1
    assert resumed["tasks"]["a"]["issue"] in scm.issues
    factory.tick("f")
    assert scm.writes == 1


@pytest.mark.parametrize("accepted", [False, True], ids=["crash-before-send", "lost-response"])
def test_restart_with_invisible_mirror_never_reposts(unbound_mirror, monkeypatch, accepted):
    cfg, store, scm, agents, _, factory = unbound_mirror
    create = scm.create_issue

    def interrupted(title, body):
        if accepted:
            create(title, body)
            raise StageBlocked("response lost", "MirrorCreateUncertain")
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(scm, "create_issue", interrupted)
        if accepted:
            factory.tick("f")
        else:
            with pytest.raises(KeyboardInterrupt):
                factory.tick("f")

    reopened = StateStore(store.path)
    try:
        resumed = FeatureFactory(Coordinator(cfg, reopened, agents.factory, scms={"demo": scm}))
        with monkeypatch.context() as patch:
            patch.setattr(scm, "find_issue", lambda marker: None)
            waiting = resumed.tick("f")
            assert scm.writes == int(accepted)
            assert waiting["error_code"] == "MirrorCreateUncertain"
        if not accepted:
            # Trusted operator has independent evidence that the POST never left the host.
            attempt = waiting["mirror_attempt"]["token"]
            resumed.reconcile_mirror("f", "a", attempt, confirmed_unsent="incident-123")
        bound = resumed.tick("f")["tasks"]["a"]
        assert scm.writes == 1
        assert reopened.feature_member(bound["identity"]) == ("f", "a")
        assert bound["issue"] in scm.issues
    finally:
        reopened.close()


@pytest.mark.parametrize(("boundary", "number", "reason"), [
    ("push", 1, "ApprovalRequired"),
    ("draft", 42, "IneligibleIssue"),
])
def test_label_revoked_during_publication_guard_wait(feature, monkeypatch, boundary, number, reason):
    from contextlib import contextmanager

    cfg, store, scm, _, coordinator, factory = feature
    cfg.projects["demo"].publication = "enabled"
    factory.import_spec("delivery", spec({"key": "a", "repo": scm.repo, "issue": 42}))
    identity = coordinator.issue_identity("demo", 42)
    acquire = store.identity_guard
    holder_ready, contended = Event(), Event()
    flock = fcntl.flock

    def holder():
        with acquire(identity):
            holder_ready.set()
            assert contended.wait(5)
            scm.issues[number] = replace(scm.issues[number], labels=())

    def observe_lock(fd, operation):
        if holder_ready.is_set() and operation == fcntl.LOCK_EX and not contended.is_set():
            try:
                return flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                contended.set()
        return flock(fd, operation)

    with ThreadPoolExecutor(max_workers=1) as pool:
        @contextmanager
        def contend_on_selected_gate(key):
            expected_pushes = int(boundary == "draft")
            intent = store.delivery("demo:issue-42") or {}
            if (intent.get("publication_intent") and key == identity
                    and scm.pushes == expected_pushes and not holder_ready.is_set()):
                competing = pool.submit(holder)
                assert holder_ready.wait(5)
            else:
                competing = None
            with acquire(key):
                if competing is not None:
                    competing.result(timeout=5)
                yield

        monkeypatch.setattr(fcntl, "flock", observe_lock)
        monkeypatch.setattr(store, "identity_guard", contend_on_selected_gate)
        result = coordinator.submit("demo", 42)
    assert contended.is_set() and result["error_code"] == reason
    assert scm.pushes == int(boundary == "draft")
    assert scm.creates == scm.updates == 0


def test_http_lost_mirror_reply_never_reposts_after_restart(unbound_mirror, monkeypatch):
    import urllib.request
    from oh_factory.scm import GitHub
    from test_github_writes import respond

    cfg, store, scm, agents, _, factory = unbound_mirror
    create = scm.create_issue
    github = GitHub(scm.repo, "TEST_TOKEN", env={"TEST_TOKEN": "sentinel"})
    posts = []

    def request(handler, req):
        assert req.get_method() == "POST"
        posts.append(req)
        payload = json.loads(req.data)
        create(payload["title"], payload["body"])
        return respond(req, 201, b"{lost reply")

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    monkeypatch.setattr(scm, "create_issue", github.create_issue)
    waiting = factory.tick("f")
    assert waiting["error_code"] == "MirrorCreateUncertain"
    receipt = waiting["mirror_attempt"]
    reopened = StateStore(store.path)
    try:
        resumed = FeatureFactory(Coordinator(cfg, reopened, agents.factory, scms={"demo": scm}))
        with monkeypatch.context() as patch:
            patch.setattr(scm, "find_issue", lambda marker: None)
            waiting = resumed.tick("f")
            assert waiting["error_code"] == "MirrorCreateUncertain"
            assert waiting["mirror_attempt"] == receipt
        bound = resumed.tick("f")["tasks"]["a"]
        assert reopened.feature_member(bound["identity"]) == ("f", "a")
        assert len(posts) == scm.writes == 1
    finally:
        reopened.close()
