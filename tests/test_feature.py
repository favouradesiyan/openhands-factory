"""Feature graph and shared delivery admission; no tracker or provider access."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from conftest import fixture_command
from test_delivery import FakeSCM, Agents, delivery
from oh_factory.config import AcpProfile
from oh_factory.coordinator import Coordinator
from oh_factory.dependencies import dependency_numbers
from oh_factory.errors import ConfigError, StageBlocked
from oh_factory.executors import AcpExecutor, StageResult
from oh_factory.feature import FeatureFactory, identity
from oh_factory.scm import Draft, Issue
from oh_factory.state import StateStore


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

    def find_draft(self, branch):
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
                return StageResult(name, "VERDICT: APPROVE", {})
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
    # The first worker exits inside the delivery lease. The replacement can finish.
    marker = workspace.parent / "interrupted-planner"
    if not marker.exists():
        marker.write_text(str(os.getpid()))
        os._exit(42)


def test_feature_can_retry_after_spawned_delivery_worker_dies(feature):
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
    resumed = FeatureFactory(restarted).tick("f")
    assert resumed["tasks"]["a"]["status"] == "dry-run", resumed
    assert store.delivery(job_id)["status"] == "dry-run"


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
    def find_draft(self, branch):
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
    store.save_delivery("demo:issue-42", {"status": "published"})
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

            class Worker:
                def result(self):
                    return {"status": "published"} if number == 42 else fn(*args)

            # Keep the reservation until results are collected, like a busy worker.
            return Worker()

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
    def publish(issue, base, branch, sha, body):
        draft = original_publish(issue, base, branch, sha, body)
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
