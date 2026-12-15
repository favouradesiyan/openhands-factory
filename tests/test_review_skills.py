"""Pinned SDK skills on exact-commit reviews, without real providers or SCM."""
import pytest
from openhands.sdk import Message, TextContent

from oh_factory.coordinator import Coordinator
from oh_factory.review_skills import code_review_context
from oh_factory.state import StateStore
from test_delivery import delivery
from test_feedback import publish, finding, repair


def test_real_delivery_distinguishes_code_review_from_finding_verification(delivery, monkeypatch):
    _, _, scm, _, coordinator = delivery
    calls = []
    execute = coordinator.execute_stage

    def capture(project, job, stage, prompt, workspace, **kwargs):
        calls.append((job, stage, kwargs.get("code_review", False)))
        return execute(project, job, stage, prompt, workspace, **kwargs)

    monkeypatch.setattr(coordinator, "execute_stage", capture)
    old = publish(delivery)
    scm.findings = [finding(delivery)]
    repair(delivery)
    result = coordinator.tick("demo", scm)
    assert result["status"] == "published" and result["reviewed_sha"] != old["reviewed_sha"]
    assert [(stage, opted_in) for _, stage, opted_in in calls] == [
        ("planner", False), ("plan_reviewer", False), ("implementer", False),
        ("diff_reviewer", True), ("diff_reviewer", False),
        ("planner", False), ("plan_reviewer", False),
        ("implementer", False), ("diff_reviewer", True),
    ]
    assert ":feedback:" in calls[4][0]


def test_sdk_loads_only_bundled_guidance_and_triggers_it():
    context = code_review_context()
    assert not context.load_user_skills and not context.load_public_skills and not context.load_project_skills
    skill, = context.skills
    assert skill.name == "factory-code-review" and not skill.mcp_tools
    assert context.get_user_message_suffix(Message(role="user", content=[TextContent(text="other task")]), []) is None
    content, names = context.get_user_message_suffix(
        Message(role="user", content=[TextContent(text="Use /factory-code-review")]), [])
    assert names == ["factory-code-review"]
    assert skill.content in content.text
    assert "VERDICT: REJECT" in content.text and "missing PR number or remote CI is not itself a finding" in content.text


@pytest.mark.parametrize("code_review", [False, True])
def test_api_agent_receives_guidance_during_sdk_fallback(tmp_path, monkeypatch, code_review):
    from test_api_fallback import ApiConversation, setup, response, transient
    seen = []
    calls = []
    original_send = ApiConversation.send_message

    def send(self, text):
        context = self.agent.agent_context
        seen.append(context.get_user_message_suffix(
            Message(role="user", content=[TextContent(text=text)]), []) if context else None)
        original_send(self, text)

    def transport(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == "first":
            raise transient()
        return response("second")

    monkeypatch.setattr(ApiConversation, "send_message", send)
    _, store, coordinator = setup(tmp_path, monkeypatch, transport)
    monkeypatch.setattr("time.sleep", lambda _: None)
    store.seed_job("review", "demo", "task", [{"stage": "implement", "role": "implement", "profile": "first"}])
    row = coordinator.execute_stage("demo", "review", "implement", "Review the exact commit", tmp_path,
                                    code_review=code_review)
    assert row.status == "completed" and row.profile == "second"
    assert calls[-1] == "second" and "first" in calls
    if code_review:
        assert seen[0][1] == ["factory-code-review"]
        assert code_review_context().skills[0].content in seen[0][0].text
    else:
        assert seen == [None]


@pytest.mark.parametrize("code_review", [False, True])
def test_acp_fallback_materializes_skill_outside_reviewed_worktree(tmp_path, acp_log, monkeypatch, code_review):
    from test_fallback import config
    from oh_factory.scm import git
    monkeypatch.setattr("time.sleep", lambda _: None)
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    git(workspace, "init")
    (workspace / "code.txt").write_text("reviewed input\n")
    git(workspace, "add", ".")
    git(workspace, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", "fixture")
    cfg = config(tmp_path, "--usage-limit")
    cfg.projects["demo"].workspace = workspace
    store = StateStore(cfg.state_db)
    store.seed_job("review", "demo", "task", [{"stage": "implement", "role": "implement", "profile": "primary"}])
    coordinator = Coordinator(cfg, store, skip_preflight=True)
    row = coordinator.execute_stage("demo", "review", "implement", "Review the exact commit", workspace,
                                    code_review=code_review)
    assert row.status == "completed" and row.profile == "fallback"
    prompts = [e["prompt"] for e in acp_log() if "prompt" in e]
    assert len(prompts) == 5  # SDK retries the primary before the fresh fallback conversation.
    materialized = list(tmp_path.rglob("factory-code-review/SKILL.md"))
    if code_review:
        assert all("factory-code-review" in p and "SKILL.md" in p for p in prompts)
        assert len(materialized) == 2
        for path in materialized:
            assert not path.is_relative_to(workspace)
            assert code_review_context().skills[0].content.strip() in path.read_text()
    else:
        assert all("factory-code-review" not in p for p in prompts)
        assert not materialized
    assert not git(workspace, "status", "--porcelain", "--untracked-files=all")
