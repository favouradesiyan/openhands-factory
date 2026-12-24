"""Credential-free delivery gates, races and crash recovery."""

from conftest import reconcile_delivery

import json
import os
import re
import shlex
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import fixture_command
from oh_factory.config import FactoryConfig
from oh_factory.coordinator import Coordinator
from oh_factory.delivery import approved
from oh_factory.errors import StageBlocked
from oh_factory.executors import StageResult
from oh_factory.scm import Draft, Issue, git, validate_draft, validate_recorded_draft
from oh_factory.state import StateStore
from oh_factory.feedback import FeedbackSnapshot


class FakeSCM:
    def require_safe_publication(self):
        # Local fake has no mutable provider URL; real GitLab publication stays guarded.
        pass

    def __init__(self):
        self.issues = {3: Issue(3, "Add answer", "Create answer.txt containing 42.",
                                "https://github.com/owner/repo/issues/3", ("factory:ready",))}
        self.remote = None
        self.draft = None
        self.calls = []
        self.pushes = 0
        self.creates = 0
        self.updates = 0
        self.crash_after_create = False
        self.advance_before_push = False
        self.findings = []
        self.ci = "pending"
        self.base_heads = {}

    def eligible_issues(self, label):
        # Deliberately return unlabeled issues too: the coordinator must filter them.
        return list(self.issues.values())

    def get_issue(self, number):
        return self.issues[number]

    def checkout(self, workspace, base, branch):
        workspace.mkdir(parents=True)
        git(workspace, "init")
        git(workspace, "config", "user.name", "Fixture")
        git(workspace, "config", "user.email", "fixture@example.invalid")
        (workspace / "README").write_text("Base\n")
        git(workspace, "add", ".")
        git(workspace, "commit", "-m", "Base")
        self.base_heads[base] = git(workspace, "rev-parse", "HEAD")
        git(workspace, "switch", "-c", branch)
        if getattr(self, "canonical_repo", None):
            return {"destination": self.canonical_repo, "base": base,
                    "sha": git(workspace, "rev-parse", "HEAD")}

    def find_draft(self, branch, *, recorded=None):
        return self.draft

    def remote_head(self, branch):
        return self.base_heads.get(branch, self.remote)

    def feedback(self, draft, bots):
        return FeedbackSnapshot(draft.sha, tuple(self.findings), self.ci)

    def push(self, workspace, branch, sha, expected):
        self.calls.append(("push", workspace, branch, sha, expected))
        self.pushes += 1
        if self.advance_before_push:
            self.remote = "remote-race"
        if self.remote != expected:
            raise StageBlocked("remote changed", "RemoteChanged")
        self.remote = sha
        if self.draft:
            self.draft = replace(self.draft, sha=sha)

    def publish(self, issue, base, branch, sha, body, *, expected_number=None):
        self.calls.append(("publish", issue, base, branch, sha, body))
        assert len(body) <= 65_536
        if expected_number is not None:
            validate_recorded_draft(self.draft, expected_number, "owner/repo", base, branch, issue, sha)
        if self.draft:
            self.updates += 1
            self.draft = replace(self.draft, body=body)
        else:
            self.creates += 1
            self.draft = Draft(7, "https://github.com/owner/repo/pull/7", "owner/repo",
                               "owner/repo", base, branch, sha, body)
        if self.crash_after_create:
            self.crash_after_create = False
            raise KeyboardInterrupt
        return self.draft


class Agents:
    def __init__(self):
        self.calls = []
        self.prompts = []
        self.hooks = {}
        self.replies = {}

    def factory(self, name, profile, env):
        outer = self

        class Agent:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir=None):
                outer.calls.append(name)
                outer.prompts.append((name, prompt))
                on_conversation(f"conversation-{len(outer.calls)}")
                if name in outer.hooks:
                    try:
                        outer.hooks[name](workspace)
                    except BaseException as exc:
                        # A hook may supply its own proof, e.g. that no turn contributed.
                        if not hasattr(exc, "stage_metadata"):
                            exc.stage_metadata = {"model": model}
                        raise
                if name == "implementer":
                    (workspace / "answer.txt").write_text("42\n")
                output = outer.replies.get(name, "Spec" if name == "planner" else "VERDICT: APPROVE")
                return StageResult(f"conversation-{len(outer.calls)}", output, {}, {"model": model})

        return Agent()


@pytest.fixture
def delivery(tmp_path):
    cfg = FactoryConfig.model_validate({
        "state_db": str(tmp_path / "state.db"),
        "profiles": {role: {"kind": "api", "model": model} for role, model in [
            ("planner", "plan-model"), ("plan_reviewer", "plan-review-model"),
            ("implementer", "implementation-model"), ("diff_reviewer", "diff-review-model"),
        ]},
        "projects": {"demo": {"scm": "github", "repo": "owner/repo", "token_env": "PUBLISHER_SECRET",
                                "workspace": str(tmp_path), "checks": ["test \"$(cat answer.txt)\" = 42"],
                                "initial_max_repairs": 0,
                                "roles": {r: r for r in ("planner", "plan_reviewer", "implementer", "diff_reviewer")}}},
    })
    store, scm, agents = StateStore(cfg.state_db), FakeSCM(), Agents()
    coordinator = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    return cfg, store, scm, agents, coordinator


def submit(delivery):
    return delivery[-1].submit("demo", 3, delivery[2])


def enable(delivery):
    delivery[0].projects["demo"].publication = "enabled"


def new_head(workspace):
    (workspace / "extra.txt").write_text("unreviewed\n")
    git(workspace, "add", ".")
    git(workspace, "commit", "-m", "Unreviewed")


def test_default_delivery_roles_and_dry_run(delivery):
    cfg, store, scm, agents, c = delivery
    assert [s.name for s in cfg.projects["demo"].stages] == list(agents_role_names())
    result = c.tick("demo", scm)
    assert result["status"] == "dry-run"
    assert scm.pushes == scm.creates == 0
    assert c.tick("demo", scm) is None
    rows = store.stages(result["job_id"])
    assert len({r.conversation_id for r in rows}) == 4
    assert rows[-1].input_sha == result["checks"]["sha"] == result["reviewed_sha"]
    evidence = json.loads(store.attempt_log(result["job_id"], "diff_reviewer")[-1]["detail"])
    assert evidence["input_sha"] == result["reviewed_sha"]


def agents_role_names():
    return ("planner", "plan_reviewer", "implementer", "diff_reviewer")


def test_both_entrypoints_require_admission(delivery):
    _, store, scm, agents, c = delivery
    scm.issues[3] = replace(scm.issues[3], labels=())
    assert c.tick("demo", scm) is None
    with pytest.raises(StageBlocked, match="ready label"):
        submit(delivery)
    assert store.delivery("demo:issue-3") is None
    assert not agents.calls


def test_configurable_label(delivery):
    cfg, _, scm, _, c = delivery
    cfg.projects["demo"].ready_label = "approved"
    assert c.tick("demo", scm) is None
    scm.issues[3] = replace(scm.issues[3], labels=("approved",))
    assert c.tick("demo", scm)["status"] == "dry-run"


def test_restart_after_draft_creation_adopts_one_draft(delivery):
    cfg, store, scm, agents, c = delivery
    enable(delivery)
    scm.crash_after_create = True
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    before = list(agents.calls)
    store.close()
    store = StateStore(cfg.state_db)
    result = Coordinator(cfg, store, agents.factory, skip_preflight=True).tick("demo", scm)
    assert result["status"] == "published"
    assert result["draft_url"] == scm.draft.url
    assert agents.calls == before
    assert scm.creates == scm.pushes == 1
    assert scm.updates == 1
    assert "Closes https://github.com/owner/repo/issues/3" in scm.draft.body


@pytest.mark.parametrize("verbose", ["checks", "planner", "diff_reviewer"])
def test_large_pr_body_preserves_publication_metadata(delivery, verbose):
    cfg, store, scm, agents, _ = delivery
    enable(delivery)
    if verbose == "checks":
        cfg.projects["demo"].checks.append(
            f'{shlex.quote(sys.executable)} -c "import sys; print(\'o\' * 70000); '
            'print(\'e\' * 70000, file=sys.stderr)"'
        )
    else:
        agents.replies[verbose] = "Details\n" * 12000 + "\nVERDICT: APPROVE"
    result = submit(delivery)
    assert result["status"] == "published", result
    assert scm.pushes == scm.creates == 1
    summary, metadata = scm.draft.body.split("\n\n---\n\n")
    assert len(summary) <= 50_000
    assert "[truncated; full output is retained in local evidence]" in summary
    fences = [l for l in summary.splitlines() if re.fullmatch(r"`{3,}(text)?", l)]
    assert len(fences) % 2 == 0, "a code fence was left open"
    assert "Review:" in summary  # truncating one section never drops a later one
    assert len(scm.draft.body) <= 65_536
    assert f"<!-- oh-factory issue: {scm.issues[3].url} -->" in metadata
    assert f"Closes {scm.issues[3].url}" in metadata
    assert f"Reviewed commit: `{result['reviewed_sha']}`" in metadata
    for command in cfg.projects["demo"].checks:
        assert f"- PASS: `{command}`" in metadata
    assert "AI-assisted" in metadata
    for row in store.stages(result["job_id"]):
        assert row.evidence_id in metadata
        assert f"{row.role}={row.model}" in metadata
    validate_draft(scm.draft, "owner/repo", "main", "factory/issue-3", scm.issues[3])
    assert scm.draft.sha == result["reviewed_sha"]


def test_fenced_uses_a_fence_longer_than_any_backtick_run_in_the_text():
    from oh_factory.delivery import _fenced

    out = _fenced("before\n```python\nx\n```\nafter", 1000)
    assert out.startswith("````text\n") and out.endswith("\n````")
    assert "[truncated" in _fenced("x" * 50, 10)


def test_implementer_leaves_changes_uncommitted_and_the_coordinator_commits(delivery):
    cfg, store, scm, agents, _ = delivery
    enable(delivery)
    seen = {}
    agents.hooks["diff_reviewer"] = lambda ws: seen.update(
        log=git(ws, "log", "--format=%an|%s", "-1"), status=git(ws, "status", "--porcelain"))
    result = submit(delivery)
    assert result["status"] == "published", result
    assert seen["status"] == ""
    assert seen["log"].endswith("|feat: implement demo:issue-3")  # made by the coordinator, not the agent


def test_oversized_pr_metadata_blocks_before_push(delivery):
    enable(delivery)
    delivery[0].profiles["planner"].model = "m" * 66000
    result = submit(delivery)
    assert result["error_code"] == "PRBodyTooLarge"
    assert delivery[2].pushes == delivery[2].creates == 0


def test_ai_disclosure_uses_completed_roles_on_resume(delivery):
    cfg, store, scm, _, _ = delivery
    result = submit(delivery)
    original_models = [r.model for r in store.stages(result["job_id"])]
    for role in agents_role_names():
        cfg.profiles[role].model = f"new-{role}"
    enable(delivery)
    assert submit(delivery)["status"] == "published"
    for model in original_models:
        assert model in scm.draft.body
    assert "new-planner" not in scm.draft.body


@pytest.mark.parametrize("stage", ["plan_reviewer", "diff_reviewer"])
@pytest.mark.parametrize("reply", ["VERDICT: REJECT", "no verdict", "VERDICT: APPROVE\nVERDICT: REJECTED"])
def test_rejections_block(delivery, stage, reply):
    enable(delivery)
    delivery[3].replies[stage] = reply
    result = submit(delivery)
    assert result["status"] == "blocked" and result["error_code"] == "ReviewRejected"
    assert delivery[2].pushes == delivery[2].creates == 0


@pytest.mark.parametrize("reply", [
    "> VERDICT: APPROVE\nVERDICT: REJECTED", "VERDICT: APPROVE\nTrailing text",
    "VERDICT: REJECT\nVERDICT: APPROVE", "VERDICT: APPROVE\nVERDICT: APPROVE", "",
])
def test_ambiguous_verdicts_reject(reply):
    assert not approved(reply)


def test_valid_verdict():
    assert approved("Evidence\nVERDICT: APPROVE\n\n")


@pytest.mark.parametrize("command", ["exit 1", "sleep 2"])
def test_failed_or_timed_out_checks_block(delivery, command):
    enable(delivery)
    delivery[0].projects["demo"].checks = [command]
    delivery[0].projects["demo"].check_timeout = .1
    result = submit(delivery)
    assert result["error_code"] == ("WorkspaceDrainRequired" if command == "sleep 2" else "CheckFailed")
    assert result["checks"]["status"] == "failed"
    assert "diff_reviewer" not in delivery[3].calls
    assert delivery[2].pushes == 0


@pytest.mark.parametrize("change,code", [(new_head, "HeadMismatch"),
    (lambda w: (w / "dirty").write_text("dirty"), "DirtyWorkspace")])
def test_reviewer_cannot_change_reviewed_tree(delivery, change, code):
    enable(delivery)
    delivery[3].hooks["diff_reviewer"] = change
    result = submit(delivery)
    assert result["error_code"] == code
    assert delivery[2].pushes == 0


def test_checks_cannot_change_head(delivery):
    enable(delivery)
    delivery[0].projects["demo"].checks = ["git commit --allow-empty -m change"]
    result = submit(delivery)
    assert result["error_code"] == "HeadMismatch"
    assert delivery[2].pushes == 0


def test_resume_compares_persisted_implementation_to_actual_reviewer(delivery):
    cfg, store, scm, agents, c = delivery
    agents.hooks["diff_reviewer"] = lambda w: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    reconcile_delivery(delivery)
    # Current implementer changes; the completed implementation retains its old model.
    cfg.profiles["implementer"].model = "new-model"
    cfg.profiles["diff_reviewer"].model = "implementation-model"
    agents.hooks.clear()
    enable(delivery)
    result = Coordinator(cfg, store, agents.factory, skip_preflight=True).submit("demo", 3, scm)
    assert result["error_code"] == "ModelConflict"
    assert store.stages("demo:issue-3")[2].model == "implementation-model"
    assert agents.calls.count("diff_reviewer") == 1
    assert scm.pushes == 0


@pytest.mark.parametrize("model", [None, "implementation-model"])
def test_unknown_or_same_model_in_another_profile_blocks(delivery, model):
    from oh_factory.config import AcpProfile
    delivery[0].profiles["diff_reviewer"] = AcpProfile(kind="acp", provider="codex", model=model)
    result = submit(delivery)
    assert result["error_code"] == "ModelConflict"


@pytest.mark.parametrize("boundary", ["before_review", "after_review"])
def test_crash_keeps_review_input_sha(delivery, monkeypatch, boundary):
    cfg, store, scm, agents, c = delivery
    complete = store.complete
    if boundary == "before_review":
        agents.hooks["diff_reviewer"] = lambda w: (_ for _ in ()).throw(KeyboardInterrupt())
    else:
        def crash(job_id, stage, output, evidence, **kwargs):
            result = complete(job_id, stage, output, evidence, **kwargs)
            if stage == "diff_reviewer":
                raise KeyboardInterrupt
            return result
        monkeypatch.setattr(store, "complete", crash)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    saved = store.stages("demo:issue-3")[-1].input_sha
    data = store.delivery("demo:issue-3")
    assert saved == data["checks"]["sha"]
    new_head(Path(data["workspace"]))
    agents.hooks.clear()
    monkeypatch.setattr(store, "complete", complete)
    enable(delivery)
    result = Coordinator(cfg, store, agents.factory, skip_preflight=True).submit("demo", 3, scm)
    assert result["error_code"] == ("WorkspaceDrainRequired" if boundary == "before_review" else "HeadMismatch")
    assert store.stages("demo:issue-3")[-1].input_sha == saved
    assert scm.pushes == 0


def test_crash_before_check_completion_keeps_checked_input(delivery, monkeypatch):
    cfg, store, scm, agents, c = delivery
    original = store.save_delivery
    def crash(job, data, **kwargs):
        if data.get("checks", {}).get("status") == "passed":
            raise KeyboardInterrupt
        original(job, data, **kwargs)
    monkeypatch.setattr(store, "save_delivery", crash)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    data = store.delivery("demo:issue-3")
    assert data["checks"]["status"] == "running"
    workspace = Path(data["workspace"])
    new_head(workspace)
    monkeypatch.setattr(store, "save_delivery", original)
    with pytest.raises(StageBlocked) as exc:
        reconcile_delivery(delivery)
    assert exc.value.code == "WorkspaceDrainRequired"
    assert store.delivery("demo:issue-3")["checks"] == data["checks"]
    assert scm.pushes == 0
    git(workspace, "reset", "--hard", data["checks"]["sha"])
    reconcile_delivery(delivery)
    assert submit(delivery)["status"] == "dry-run"
    assert scm.pushes == 0


@pytest.mark.parametrize("edit", [
    {"draft": False}, {"open": False}, {"repo": "other/repo"}, {"head_repo": "fork/repo"},
    {"base": "other"}, {"body": "Closes some other issue"}, {"branch": "other"},
])
def test_adopt_only_matching_open_drafts(delivery, edit):
    enable(delivery)
    assert submit(delivery)["status"] == "published"
    scm = delivery[2]
    scm.draft = replace(scm.draft, **edit)
    result = submit(delivery)
    assert result["error_code"] == "DraftMismatch"
    assert scm.pushes == scm.creates == 1 and scm.updates == 0


def test_remotely_advanced_branch_blocks_before_push(delivery):
    enable(delivery)
    assert submit(delivery)["status"] == "published"
    delivery[2].remote = "maintainer-commit"
    delivery[2].draft = replace(delivery[2].draft, sha="maintainer-commit")
    result = submit(delivery)
    assert result["error_code"] == "HeadMismatch"
    assert delivery[2].pushes == 1 and delivery[2].updates == 0


def test_remote_race_is_guarded(delivery):
    enable(delivery)
    delivery[2].advance_before_push = True
    assert submit(delivery)["error_code"] == "RemoteChanged"
    assert delivery[2].remote == "remote-race" and delivery[2].creates == 0


def test_label_revoked_during_turn_blocks(delivery):
    scm, agents = delivery[2:4]
    enable(delivery)
    agents.hooks["implementer"] = lambda w: scm.issues.update({3: replace(scm.issues[3], labels=())})
    assert submit(delivery)["error_code"] == "IneligibleIssue"
    assert scm.pushes == 0


@pytest.mark.parametrize("field", ["title", "body"])
def test_requirements_changed_during_turn_block_publication(delivery, field):
    _, store, scm, agents, _ = delivery
    enable(delivery)
    agents.hooks["diff_reviewer"] = lambda w: scm.issues.update({
        3: replace(scm.issues[3], **{field: "Changed requirements"})
    })
    result = submit(delivery)
    assert result["status"] == "blocked" and result["error_code"] == "RequirementsChanged"
    assert "stale requirements" in result["error"] and "retry" in result["error"]
    assert len(result["issue_snapshot"]) == 64
    assert store.delivery(result["job_id"])["issue_snapshot"] == result["issue_snapshot"]
    assert scm.pushes == scm.creates == 0


@pytest.mark.parametrize("field", ["title", "body", "missing_snapshot"])
def test_resume_cannot_rebind_issue_snapshot(delivery, field):
    cfg, store, scm, agents, _ = delivery
    initial = submit(delivery)
    before = list(agents.calls)
    if field == "missing_snapshot":
        legacy = dict(initial)
        del legacy["issue_snapshot"]
        store.save_delivery(initial["job_id"], legacy)
    else:
        scm.issues[3] = replace(scm.issues[3], **{field: "Changed requirements"})
    enable(delivery)
    store.close()
    store = StateStore(cfg.state_db)
    result = Coordinator(cfg, store, agents.factory, skip_preflight=True).tick("demo", scm)
    assert result["status"] == "blocked" and result["error_code"] == "RequirementsChanged"
    assert result.get("issue_snapshot") == (None if field == "missing_snapshot" else initial["issue_snapshot"])
    assert agents.calls == before
    assert scm.pushes == scm.creates == 0
    store.close()


def test_submit_and_tick_respect_existing_lease(delivery):
    cfg, store, scm, agents, c = delivery
    assert store.claim("demo:issue-3", "other", 60)
    assert submit(delivery) is None
    assert c.tick("demo", scm) is None
    assert not agents.calls
    assert not store.renew("demo:issue-3", "wrong", 60)
    store.release("demo:issue-3", "wrong")
    assert store.owns("demo:issue-3", "other")


def test_long_turn_renews_lease(delivery):
    cfg, store, scm, agents, c = delivery
    cfg.projects["demo"].lease_seconds = 1
    observed = []
    def long_turn(workspace):
        time.sleep(1.2)
        observed.append(store.claim("demo:issue-3", "competitor", 1))
    agents.hooks["implementer"] = long_turn
    assert submit(delivery)["status"] == "dry-run"
    assert observed == [False]


def test_expired_worker_cannot_overlap_or_publish(delivery, monkeypatch):
    cfg, store, scm, agents, c = delivery
    enable(delivery)
    attempted = []
    def lose_ownership(workspace):
        # Expire the first worker while it is still in a turn; another worker claims it.
        with store.db:
            store.db.execute("UPDATE leases SET expires=0 WHERE job_id='demo:issue-3'")
        replacement = StateStore(cfg.state_db)
        rival = Coordinator(cfg, replacement, agents.factory, skip_preflight=True)
        attempted.append(rival.tick("demo", scm))
        replacement.close()
    agents.hooks["implementer"] = lose_ownership
    with pytest.raises(StageBlocked, match="lease ownership lost"):
        submit(delivery)
    assert attempted == [None]  # checkout lock forbids overlapping turns
    assert agents.calls.count("implementer") == 1 and scm.pushes == 0


def test_real_acp_delivery_with_publisher_secret_isolated(delivery, monkeypatch, acp_log):
    from oh_factory.config import AcpProfile
    cfg, store, scm, agents, _ = delivery
    monkeypatch.setenv("PUBLISHER_SECRET", "publisher-sentinel")
    monkeypatch.setenv("GH_TOKEN", "publisher-sentinel")
    for role in agents_role_names():
        cfg.profiles[role] = AcpProfile(kind="acp", provider="codex", model=f"{role}-model",
                                       command=fixture_command("--delivery"), prompt_timeout=10)
    c = Coordinator(cfg, store, skip_preflight=True)
    result = c.tick("demo", scm)
    assert result["status"] == "dry-run", result
    prompts = [e for e in acp_log() if e.get("method") == "session/prompt"]
    assert len(prompts) == 4
    assert all(not e["publisher_present"] for e in acp_log() if "publisher_present" in e)
    assert os.environ["PUBLISHER_SECRET"] == "publisher-sentinel"


def test_dry_run_can_be_enabled_on_next_tick(delivery):
    assert submit(delivery)["status"] == "dry-run"
    enable(delivery)
    assert delivery[-1].tick("demo", delivery[2])["status"] == "published"


def test_api_terminal_and_checks_do_not_inherit_publisher_tokens(delivery, monkeypatch, tmp_path):
    from conftest import StubConversation
    from oh_factory.executors import ApiExecutor
    from openhands.tools.terminal import TerminalAction, TerminalExecutor, TerminalTool
    cfg, store, scm, agents, _ = delivery
    for key in ("PUBLISHER_SECRET", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.setenv(key, "publisher-sentinel")
    monkeypatch.setenv("PLANNER_CRED", "model-sentinel")
    cfg.profiles["planner"].api_key_env = "PLANNER_CRED"
    # Also exercise the actual API terminal backend, without making an LLM request.
    class TerminalConversation(StubConversation):
        def run(self):
            tool = next(t for t in self.agent.tools if t.name == TerminalTool.name)
            assert tool.params["terminal_type"] == "subprocess"
            terminal = TerminalExecutor(working_dir=self.workspace, **tool.params)
            try:
                observation = terminal(TerminalAction(command=(
                    "env > terminal-environment.txt")))
                assert observation.exit_code == 0
            finally:
                terminal.close()
            super().run()

    def factory(name, profile, env):
        return ApiExecutor(name, profile, env=env, conversation_factory=TerminalConversation)

    c = Coordinator(cfg, store, factory, skip_preflight=True)
    store.seed_job("environment", "demo", "test", [
        {"stage": "implementer", "role": "implementer", "profile": "implementer", "model": "implementation-model"}
    ])
    c.execute_stage("demo", "environment", "implementer", "test", tmp_path)
    text = (tmp_path / "terminal-environment.txt").read_text()
    assert "PLANNER_CRED=model-sentinel" in text
    assert "publisher-sentinel" not in text
    assert not any(k + "=" in text for k in ("PUBLISHER_SECRET", "GH_TOKEN", "GITHUB_TOKEN"))
    assert os.environ["PUBLISHER_SECRET"] == "publisher-sentinel"
    cfg.projects["demo"].checks = ['test -z "$PUBLISHER_SECRET$GH_TOKEN$GITHUB_TOKEN"']
    assert Coordinator(cfg, store, agents.factory, skip_preflight=True).tick("demo", scm)["status"] == "dry-run"


def test_tick_moves_past_a_blocked_issue(delivery):
    _, _, scm, agents, c = delivery
    agents.replies["plan_reviewer"] = "VERDICT: REJECT"
    assert c.tick("demo", scm)["status"] == "blocked"
    scm.issues[4] = replace(scm.issues[3], number=4, url="https://github.com/owner/repo/issues/4")
    agents.replies.clear()
    result = c.tick("demo", scm)
    assert result["job_id"] == "demo:issue-4" and result["status"] == "dry-run"


def test_completed_review_without_input_sha_is_not_adopted(delivery):
    cfg, store, scm, agents, c = delivery
    assert submit(delivery)["status"] == "dry-run"
    with store.db:
        store.db.execute("UPDATE stages SET input_sha=NULL WHERE stage='diff_reviewer'")
    enable(delivery)
    assert submit(delivery)["error_code"] == "HeadMismatch"
    assert scm.pushes == 0


def test_saved_job_identity_is_validated(delivery):
    cfg, store, scm, agents, c = delivery
    store.seed_job("demo:issue-3", "demo", "an unrelated smoke task", [])
    before = store.manual_snapshot("demo:issue-3")
    with pytest.raises(StageBlocked) as refused:
        submit(delivery)
    assert refused.value.code == "JobOwnershipConflict"
    assert store.delivery("demo:issue-3") is None and store.manual_snapshot("demo:issue-3") == before
    assert not agents.calls


def test_resume_refuses_changed_repository(delivery):
    cfg, store, scm, agents, c = delivery
    assert submit(delivery)["status"] == "dry-run"
    cfg.projects["demo"].repo = "other/repo"
    assert submit(delivery)["error_code"] == "SourceMismatch"
    assert store.delivery("demo:issue-3")["status"] == "blocked"


def test_restart_after_push_reconciles_branch_before_creating_draft(delivery, monkeypatch):
    cfg, store, scm, agents, c = delivery
    enable(delivery)
    push = scm.push
    def interrupted_push(*args):
        push(*args)
        raise KeyboardInterrupt
    monkeypatch.setattr(scm, "push", interrupted_push)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    assert scm.pushes == 1 and scm.creates == 0
    result = Coordinator(cfg, store, agents.factory, skip_preflight=True).tick("demo", scm)
    assert result["status"] == "published"
    assert scm.pushes == scm.creates == 1


def test_existing_runner_database_migrates_without_losing_stages(tmp_path):
    path = tmp_path / "legacy.db"
    store = StateStore(path)
    store.seed_job("legacy", "demo", "task", [{"stage": "implement", "role": "implement",
                                               "profile": "impl", "model": "model"}])
    store.start_attempt("legacy", "implement")
    store.complete("legacy", "implement", "old evidence", {})
    with store.db:
        store.db.execute("ALTER TABLE stages DROP COLUMN input_sha")
    store.close()
    migrated = StateStore(path)
    row = migrated.stages("legacy")[0]
    assert row.status == "completed" and row.output == "old evidence" and row.input_sha is None
    assert migrated.claim("new", "owner", 1)
    migrated.release("new", "owner")
    migrated.close()


def test_pr_discloses_effective_fallback_profiles_and_retained_models(delivery):
    # Real SDK and ACP fixture, with publication confined to FakeSCM.
    cfg, store, scm, agents, coordinator = delivery
    from oh_factory.config import AcpProfile
    from oh_factory.coordinator import default_executor_factory
    from conftest import fixture_command
    from unittest.mock import patch
    for role, profile in list(cfg.profiles.items()):
        cfg.profiles[role] = AcpProfile(kind="acp", provider="codex", model=profile.model,
                                       command=fixture_command("--delivery"))
    cfg.profiles["implementer"].command = fixture_command("--delivery", "--usage-limit", "--partial-work")
    cfg.profiles["implementer"].fallback = ["implementation-fallback"]
    cfg.profiles["implementation-fallback"] = AcpProfile(kind="acp", provider="codex", model="fallback-implementation-model",
                                                         command=fixture_command("--delivery"))
    coordinator.executor_factory = default_executor_factory
    enable(delivery)
    with patch("time.sleep", lambda delay: None):
        stopped = submit(delivery)
        # The primary left partial work, so its fallback waits for an attested drain.
        assert stopped["error_code"] == "WorkspaceDrainRequired", stopped
        assert store.stages(stopped["job_id"])[2].profile == "implementer"
        assert store.circuit("implementer") and scm.pushes == scm.creates == 0
        reconcile_delivery(delivery)
        result = submit(delivery)
    assert result["status"] == "published", result
    row = store.stages(result["job_id"])[2]
    assert row.profile == "implementation-fallback"
    assert '"implementation-model", "fallback-implementation-model"' in row.models
    assert "profile implementation-fallback" in scm.draft.body
    assert "fallback-implementation-model" in scm.draft.body and "UsageLimit" in scm.draft.body


def test_requirements_error_preserves_interrupted_unknown_author(delivery):
    cfg, store, scm, agents, _ = delivery
    enable(delivery)
    original_issue = scm.issues[3]
    original_author = cfg.profiles["implementer"].model
    interrupted = False

    def factory(name, profile, env):
        nonlocal interrupted
        if name == "implementer" and not interrupted:
            class UnknownAuthor:
                def run_stage(self, prompt, workspace, *unused):
                    nonlocal interrupted
                    interrupted = True
                    (workspace / "partial.txt").write_text("uncheckpointed author work")
                    raise KeyboardInterrupt
            return UnknownAuthor()
        return agents.factory(name, profile, env)

    with pytest.raises(KeyboardInterrupt):
        Coordinator(cfg, store, factory, skip_preflight=True).submit("demo", 3, scm)
    # The entered executor gave no evidence, so the unknown author is checkpointed immediately.
    assert store.contributing_models("demo:issue-3", "implementer") == [None]
    store.close()
    store = StateStore(cfg.state_db)
    coordinator = Coordinator(cfg, store, factory, skip_preflight=True)
    reconcile_delivery((cfg, store, scm, agents, coordinator))
    scm.issues[3] = replace(original_issue, body="Changed requirements")
    assert coordinator.submit("demo", 3, scm)["error_code"] == "RequirementsChanged"
    assert store.contributing_models("demo:issue-3", "implementer") == [None]
    store.close()
    store = StateStore(cfg.state_db)
    scm.issues[3] = original_issue
    cfg.profiles["implementer"].model = "replacement-author"
    cfg.profiles["diff_reviewer"].model = original_author
    result = Coordinator(cfg, store, factory, skip_preflight=True).submit("demo", 3, scm)
    assert result["error_code"] == "ModelIdentityMissing"
    assert store.contributing_models("demo:issue-3", "implementer") == [None, "replacement-author"]
    assert (Path(result["workspace"]) / "partial.txt").exists()
    assert "diff_reviewer" not in agents.calls
    assert scm.pushes == scm.creates == 0
    store.close()


def test_first_targeted_submit_publishes_before_replay(delivery):
    cfg, store, scm, agents, first_runner = delivery
    enable(delivery)
    assert store.delivery("demo:issue-3") is None
    assert scm.draft is None

    first = first_runner.submit("demo", 3, scm)
    assert first["status"] == "published"
    assert scm.creates == scm.pushes == 1
    identity = (scm.draft.number, scm.draft.url, scm.draft.sha)
    assert (first["draft_number"], first["draft_url"], first["reviewed_sha"]) == identity
    calls = list(agents.calls)

    reopened = StateStore(cfg.state_db)
    try:
        second_runner = Coordinator(cfg, reopened, agents.factory, skip_preflight=True)
        second = second_runner.submit("demo", 3, scm)
        assert second["status"] == "published"
        assert (second["draft_number"], second["draft_url"], second["reviewed_sha"]) == identity
        assert (scm.draft.number, scm.draft.url, scm.draft.sha) == identity
        assert agents.calls == calls
        assert scm.creates == scm.pushes == 1
    finally:
        reopened.close()


@pytest.fixture
def credential_delivery(delivery, monkeypatch):
    from oh_factory.redaction import is_secret_key
    assert all(not is_secret_key(n) for n in ("PLANNER_CRED", "ALIAS_VAR", "TZ"))
    assert all(is_secret_key(n) for n in ("EXTRA_API_KEY", "SERVICE_TOKEN", "CLOUD_SECRET"))
    values = {
        "PLANNER_CRED": "sk-synth-model-0001",
        "ALIAS_VAR": "sk-synth-model-0001",
        "TZ": "sk-synth-model-0001",
        "EXTRA_API_KEY": "plan-model-synth-0005",
        "SERVICE_TOKEN": 'tok"synth\\path-0002',
        "CLOUD_SECRET": json.dumps({"account": "synth-cloud-0004", "region": "x"}),
        "PUBLISHER_SECRET": "ghp-synth-pub-0003",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    cfg, store, scm, agents, _ = delivery
    cfg.profiles["planner"].api_key_env = "PLANNER_CRED"
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    return cfg, store, scm, agents, c


SYNTHETIC_SECRETS = (
    "sk-synth-model-0001", "plan-model-synth-0005", 'tok"synth\\path-0002',
    json.dumps('tok"synth\\path-0002')[1:-1], "ghp-synth-pub-0003", "synth-cloud-0004",
)


def assert_credential_free(value):
    if isinstance(value, str):
        assert all(secret not in value for secret in SYNTHETIC_SECRETS), value[:1000]
    elif isinstance(value, (tuple, list)):
        for item in value:
            assert_credential_free(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            assert_credential_free(key)
            assert_credential_free(item)
    else:
        from dataclasses import asdict, is_dataclass
        if is_dataclass(value):
            assert_credential_free(asdict(value))


def printing_command(value):
    return "printf '%s\\n' " + shlex.quote(value)


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_checks_have_minimal_credential_free_environment(credential_delivery, monkeypatch, tmp_path, provider):
    cfg, store, scm, agents, c = credential_delivery
    for key, value in {"UNRELATED_SETTING": "1", "SSH_AUTH_SOCK": "/tmp/agent.sock",
                       "HTTPS_PROXY": "http://user:pw@proxy:1", "NO_PROXY": "localhost"}.items():
        monkeypatch.setenv(key, value)
    cfg.projects["demo"].scm = provider
    scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
    scm.repo_aliases = {cfg.projects["demo"].repo, scm.canonical_repo}
    output = tmp_path / "check-env.txt"
    cfg.projects["demo"].checks = [f"env > {shlex.quote(str(output))}"]
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    assert c.agent_env["PLANNER_CRED"] == "sk-synth-model-0001"
    result = c.submit("demo", 3, scm)
    assert result["status"] == "dry-run", result
    text = output.read_text()
    assert_credential_free(text)
    env = dict(line.split("=", 1) for line in text.splitlines())
    assert not set(env) & {"PLANNER_CRED", "ALIAS_VAR", "TZ", "SERVICE_TOKEN", "CLOUD_SECRET",
                           "EXTRA_API_KEY", "PUBLISHER_SECRET", "SSH_AUTH_SOCK", "UNRELATED_SETTING", "HTTPS_PROXY"}
    assert env["PATH"] == os.environ["PATH"]
    assert env["NO_PROXY"] == "localhost"
    if provider == "gitlab":
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull


def test_check_environment_filters_aliases_and_authenticated_proxies():
    from oh_factory.environment import check_environment
    assert check_environment({"TZ": "Europe/London"}, {"secret"}) == {"TZ": "Europe/London"}
    assert check_environment({"TZ": "secret", "LC_TEST": "secret"}, {"secret"}) == {}
    assert check_environment({"HTTPS_PROXY": "http://proxy:80", "http_proxy": "user:pw@proxy:80",
                              "ALL_PROXY": "http://[invalid"}, set()) == {"HTTPS_PROXY": "http://proxy:80"}
    for proxy in ("//user:pw@proxy:80", "///user:pw@proxy:80", "http:///proxy", "//", "/proxy",
                  "http://proxy:bad", "http://proxy:99999", "proxy/path@host", "http://proxy host"):
        assert check_environment({"HTTPS_PROXY": proxy}, set()) == {}
    assert check_environment({"HTTPS_PROXY": "//proxy:80"}, set()) == {"HTTPS_PROXY": "//proxy:80"}
    bypass = "localhost,[::1],127.0.0.0/8,::1,fe80::1%en0,.example.com:8080"
    assert check_environment({"NO_PROXY": bypass}, set()) == {"NO_PROXY": bypass}
    for bypass in ("127.0.0.0/8,//user:pw@proxy:80", "localhost,user:pw@proxy:80",
                   "localhost,fe80::1%user:pw@proxy:80",
                   "localhost,http://proxy", "localhost,invalid/path", "localhost,[invalid"):
        assert check_environment({"NO_PROXY": bypass}, set()) == {}


@pytest.mark.parametrize("secret", SYNTHETIC_SECRETS)
def test_credential_assertion_checks_actual_publisher_strings(secret):
    with pytest.raises(AssertionError):
        assert_credential_free(("publish", {"body": [secret]}))


@pytest.mark.parametrize("repairs", [0, 2])
def test_agent_credentials_redacted_before_prompts_and_publication(credential_delivery, repairs):
    cfg, store, scm, agents, _ = credential_delivery
    enable(credential_delivery)
    cfg.projects["demo"].initial_max_repairs = repairs
    raw = "Spec sk-synth-model-0001 " + json.dumps({"cfg": {"token": "sk-synth-model-0001",
        "cloud": {"region": "x", "account": "synth-cloud-0004"}}})
    raw += '\ninch 12" log: ' + json.dumps(json.dumps({
        "region": "x", "account": "synth-cloud-0004"}))
    agents.replies["planner"] = raw
    agents.replies["diff_reviewer"] = raw + "\nVERDICT: APPROVE"
    result = submit(credential_delivery)
    assert result["status"] == "published", result
    assert [call[0] for call in scm.calls] == ["push", "publish"]
    for _, prompt in agents.prompts:
        assert_credential_free(prompt)
    for call in scm.calls:
        assert_credential_free(call)
    assert store.stages(result["job_id"])[0].output == raw
    assert store.stages(result["job_id"])[-1].output == raw + "\nVERDICT: APPROVE"
    assert "[REDACTED]" in scm.draft.body


def test_draft_redacts_before_truncation(credential_delivery):
    cfg, store, scm, agents, _ = credential_delivery
    enable(credential_delivery)
    raw = "x" * (12_000 - 8) + "sk-synth-model-0001"
    # Generate filler in the subprocess so the displayed command stays short.
    cfg.projects["demo"].checks = [f'{shlex.quote(sys.executable)} -c '
        + shlex.quote('print("x" * (12000 - 8) + "sk-synth-model-0001")')]
    result = submit(credential_delivery)
    assert result["status"] == "published", result
    assert [call[0] for call in scm.calls] == ["push", "publish"]
    assert "sk-synth" not in scm.draft.body
    assert "[truncated; full output is retained in local evidence]" in scm.draft.body
    assert result["checks"]["results"][0]["stdout"] == raw + "\n"


def test_oversized_review_is_omitted_from_draft(credential_delivery):
    cfg, store, scm, agents, _ = credential_delivery
    enable(credential_delivery)
    raw = "x" * 210_000 + "sk-synth-model-0001\nVERDICT: APPROVE"
    agents.replies["diff_reviewer"] = raw
    result = submit(credential_delivery)
    assert result["status"] == "published", result
    assert [call[0] for call in scm.calls] == ["push", "publish"]
    assert "[output omitted:" in scm.draft.body
    assert "PASS:" in scm.draft.body and result["reviewed_sha"] in scm.draft.body
    assert_credential_free(scm.draft.body)
    assert store.stages(result["job_id"])[-1].output == raw


def test_oversized_planner_blocks_before_review_or_checks(credential_delivery):
    cfg, store, scm, agents, _ = credential_delivery
    enable(credential_delivery)
    agents.replies["planner"] = "x" * 210_000 + "sk-synth-model-0001"
    result = submit(credential_delivery)
    assert result["error_code"] == "PromptRedactionLimit"
    assert agents.calls == ["planner"] and not scm.calls
    assert not result.get("checks")
    assert store.stages(result["job_id"])[1].attempts == 0


def test_fallback_model_and_reason_redacted_in_draft(credential_delivery, monkeypatch):
    from oh_factory.config import AcpProfile
    from oh_factory.coordinator import default_executor_factory
    from oh_factory.fallback import ProviderFailure
    cfg, store, scm, agents, _ = credential_delivery
    for role, profile in list(cfg.profiles.items()):
        cfg.profiles[role] = AcpProfile(kind="acp", provider="codex", model=profile.model,
                                       command=fixture_command("--delivery"))
    cfg.profiles["planner"].fallback = ["planner-fallback"]
    cfg.profiles["planner-fallback"] = AcpProfile(kind="acp", provider="codex",
        model="plan-model-synth-0005", command=fixture_command("--delivery"))
    monkeypatch.setenv("FALLBACK_TEST_KEY", "sk-synth-model-0001")
    class FailingPlanner:
        def run_stage(self, *args, **kwargs):
            error = ProviderFailure("quota for sk-synth-model-0001", "UsageLimit")
            error.stage_metadata = {"contributed": False, "model": None, "models": []}
            raise error
    def factory(name, profile, env):
        return FailingPlanner() if name == "planner" else default_executor_factory(name, profile, env)
    enable(credential_delivery)
    monkeypatch.setattr(time, "sleep", lambda delay: None)
    c = Coordinator(cfg, store, factory, skip_preflight=True)
    result = c.submit("demo", 3, scm)
    assert result["status"] == "published", result
    assert [call[0] for call in scm.calls] == ["push", "publish"]
    rows = store.stages(result["job_id"])
    assert rows[0].profile == "planner-fallback"
    assert rows[0].fallback_reason == "UsageLimit: planner: provider usage limit reached"
    assert "plan-model-synth-0005" in rows[0].models
    assert rows[1].status == "completed"
    for call in scm.calls:
        assert_credential_free(call)
    assert all(text in scm.draft.body for text in ("planner=", "profile planner-fallback", "UsageLimit"))


@pytest.mark.parametrize("repairs,code", [(0, "PromptRedactionLimit"), (2, "InitialRepairHistoryTooLarge")])
def test_prompt_redaction_limit_cli_recovery_preserves_pinned_checks(credential_delivery, monkeypatch, tmp_path, capsys, repairs, code):
    from oh_factory import cli
    cfg, store, scm, agents, _ = credential_delivery
    enable(credential_delivery)
    cfg.projects["demo"].initial_max_repairs = repairs
    counter = tmp_path / "check-counter"
    cfg.projects["demo"].checks = [f'{shlex.quote(sys.executable)} -c ' + shlex.quote(
        f'from pathlib import Path; p=Path({str(counter)!r}); p.open("a").write("x"); '
        'print("x" * 250000 + "sk-synth-model-0001")')]
    config_path = str(tmp_path / "config.toml")
    constructions = []
    def load(path):
        assert str(path) == config_path
        return cfg
    def coordinator(config, state):
        constructions.append(True)
        return Coordinator(config, state, agents.factory, skip_preflight=True, scms={"demo": scm})
    monkeypatch.setattr(cli, "load_config", load)
    monkeypatch.setattr(cli, "Coordinator", coordinator)
    argv = ["submit", "-c", config_path, "--project", "demo", "--issue", "3"]
    assert cli.main(argv) == 2
    output = capsys.readouterr().out
    assert f"[{code}]" in output
    assert_credential_free(output)
    assert agents.calls == ["planner", "plan_reviewer", "implementer"] and not scm.calls
    saved = store.delivery("demo:issue-3")
    checks = json.dumps(saved["checks"])
    assert saved["checks"]["status"] == "passed"
    assert saved["checks"]["sha"] == git(Path(saved["workspace"]), "rev-parse", "HEAD")
    assert "sk-synth-model-0001" in saved["checks"]["results"][0]["stdout"]
    if repairs:
        assert saved["initial_repair"]["commands"] == cfg.projects["demo"].checks
    rows = store.stages("demo:issue-3")
    assert rows[-1].attempts == 0
    calls = list(agents.calls)
    cli.main(["tick", "-c", config_path, "--project", "demo"])
    assert cli.main(argv) == 2
    assert agents.calls == calls and counter.read_text() == "x"
    assert json.dumps(store.delivery("demo:issue-3")["checks"]) == checks
    assert cli.main(["status", "-c", config_path, "--job-id", "demo:issue-3"]) == 0
    scm.issues[4] = replace(scm.issues[3], number=4, url="https://github.com/owner/repo/issues/4")
    cfg.projects["demo"].checks = ["true"]
    assert cli.main(["submit", "-c", config_path, "--project", "demo", "--issue", "4"]) == 0
    assert [call[0] for call in scm.calls] == ["push", "publish"]
    assert scm.draft.url in capsys.readouterr().out
    assert_credential_free(agents.prompts[-1][1])
    before_archive = store.stages("demo:issue-3")
    assert cli.main(["archive-run", "-c", config_path, "--job-id", "demo:issue-3",
        "--resolved-by", scm.draft.url, "--reason", "PromptRedactionLimit: replaced by narrower issue"]) == 0
    assert json.dumps(store.delivery("demo:issue-3")["checks"]) == checks
    assert store.stages("demo:issue-3") == before_archive == rows
    before_invalid = len(constructions)
    for args in (["submit", "--project", "demo", "--issue", "4"],
                 ["submit", "-c", config_path, "--issue", "4"],
                 ["archive-run", "--job-id", "x", "--resolved-by", "https://x", "--reason", "r"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(args)
        assert exc.value.code == 2
    assert len(constructions) == before_invalid


@pytest.mark.parametrize("extra", [[1, 2], {}, [{"empty": {}}, []]])
@pytest.mark.parametrize("depth", [1, 3])
@pytest.mark.parametrize("prefix", ['inch 12" log: ', "C:\\"])
def test_escaped_structured_credentials_with_containers_in_delivery(credential_delivery, monkeypatch, extra, depth, prefix):
    cfg, store, scm, agents, _ = credential_delivery
    secret = json.dumps({"account": "synth-cloud-0004", "region": extra})
    monkeypatch.setenv("CLOUD_SECRET", secret)
    coordinator = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    encoded = json.dumps({"region": extra, "account": "synth-cloud-0004"})
    for _ in range(depth):
        encoded = json.dumps(encoded)
    raw = prefix + encoded
    agents.replies["planner"] = raw
    agents.replies["diff_reviewer"] = raw + "\nVERDICT: APPROVE"
    cfg.projects["demo"].checks = [printing_command(raw)]
    enable(credential_delivery)
    result = coordinator.submit("demo", 3, scm)
    assert result["status"] == "published", result
    assert [call[0] for call in scm.calls] == ["push", "publish"]
    for _, prompt in agents.prompts:
        assert_credential_free(prompt)
    for call in scm.calls:
        assert_credential_free(call)
    assert "[REDACTED]" in scm.draft.body
    assert result["checks"]["results"][0]["stdout"] == raw + "\n"
    assert result["checks"]["commands"] == [printing_command(raw)]
    assert store.stages(result["job_id"])[0].output == raw
    assert store.stages(result["job_id"])[-1].output == raw + "\nVERDICT: APPROVE"


@pytest.mark.parametrize("case", ["backslash", "literal", "structured"])
def test_check_stream_boundary_cannot_hide_credential(credential_delivery, monkeypatch, case):
    cfg, store, scm, agents, _ = credential_delivery
    monkeypatch.setenv("CLOUD_SECRET", json.dumps({"account": "synth-cloud-0004", "region": [1, 2]}))
    encoded = json.dumps(json.dumps({"region": [1, 2], "account": "synth-cloud-0004"}))
    stdout = "C:\\"
    if case == "literal":
        stdout, encoded = "sk-synth-mo", "del-0001"
    command = "printf '%s' " + shlex.quote(stdout) + "; " + printing_command(encoded) + " >&2"
    if case == "structured":
        monkeypatch.setenv("CLOUD_SECRET", json.dumps({"value": "synth-cloud-0004", "api_key": "first-part"}))
        stdout, encoded = '{"api_key": "first-part", ', '"value": "synth-cloud-0004"}'
        script = f"import sys; value=sys.stdin.read(); sys.stdout.write(value[:{len(stdout)}]); sys.stderr.write(value[{len(stdout)}:])"
        command = printing_command(stdout + encoded) + " | " + shlex.quote(sys.executable) + " -c " + shlex.quote(script)
    coordinator = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    cfg.projects["demo"].checks = [command]
    enable(credential_delivery)
    result = coordinator.submit("demo", 3, scm)
    assert result["status"] == "published", result
    assert [call[0] for call in scm.calls] == ["push", "publish"]
    assert_credential_free(agents.prompts)
    assert_credential_free(scm.calls)
    assert "[REDACTED]" in scm.draft.body
    check = result["checks"]["results"][0]
    assert check["stdout"] == stdout
    assert check["stderr"] == encoded + "\n"
    assert check["command"] == command
    from oh_factory.delivery import Delivery
    history = {"initial_repair": {"version": 2, "receipts": [{"stage": "checks",
        "input": result["checks"], "checks": result["checks"], "snapshots": {}}]}}
    original = json.dumps(history)
    presented = Delivery(coordinator, "demo", scm)._initial_history(history)
    assert_credential_free(presented)
    assert "[REDACTED]" in presented
    assert json.dumps(history) == original
    receipt = json.loads(presented.split("\n")[-1])[0]
    assert receipt["checks"]["sha"] == result["checks"]["sha"]
    assert receipt["checks"]["results"][0]["exit_code"] == 0


def test_ordinary_quoted_check_output_fits_prompt_redaction_budget(credential_delivery):
    cfg, store, scm, agents, coordinator = credential_delivery
    output = ",".join(['"ok"'] * 1_500)
    cfg.projects["demo"].checks = [printing_command(output)]
    enable(credential_delivery)
    result = coordinator.submit("demo", 3, scm)
    assert result["status"] == "published", result
    assert [call[0] for call in scm.calls] == ["push", "publish"]
    assert_credential_free(agents.prompts)
    assert_credential_free(scm.calls)
    assert result["checks"]["results"][0]["stdout"] == output + "\n"
    assert "[output omitted:" not in scm.draft.body
