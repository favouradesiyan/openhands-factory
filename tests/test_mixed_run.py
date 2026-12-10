"""Mixed run: Codex-ACP -> Claude-ACP -> API role, with real ACP fixtures and a stubbed API side."""

from conftest import StubConversation
from oh_factory.config import load_config
from oh_factory.coordinator import Coordinator, default_executor_factory
from oh_factory.executors import ApiExecutor
from oh_factory.state import StateStore


def _factory(name, profile, env):
    if profile.kind == "api":
        return ApiExecutor(name, profile, conversation_factory=StubConversation, env=env)
    return default_executor_factory(name, profile, env)


def test_mixed_roles_run_independent_conversations(mixed_config, tmp_path, fake_env, acp_log):
    StubConversation.prompts.clear()
    cfg = load_config(mixed_config)
    store = StateStore(cfg.state_db)
    rows = Coordinator(cfg, store, _factory, env=fake_env).run_job(
        "demo", "job-1", "add a feature"
    )

    assert [r.status for r in rows] == ["completed"] * 3
    assert [r.profile for r in rows] == ["codex", "claude", "internal"]
    assert len({r.conversation_id for r in rows}) == 3
    assert all(r.evidence_id for r in rows)

    # ACP stages ran through the real SDK against the fixture, twice.
    assert [e["method"] for e in acp_log() if e.get("method") == "session/prompt"] == [
        "session/prompt"
    ] * 2
    implement, review, verify = rows
    assert "IMPLEMENT: add a feature" in implement.output
    # Handoff: each stage prompt carries the previous stage's output.
    assert implement.output in review.output
    assert StubConversation.prompts == [f"VERIFY after review: {review.output}"]
    assert verify.output == "api-stub reply"
    assert rows[0].model == "fake-default"  # reported ACP default, not an unset config value
    assert rows[1].model == "claude-review-model"
    assert rows[2].model == "openai/internal-model"  # effective model from the profile
    # The role's model override actually reached the ACP server, not just the DB.
    assert [e["model"] for e in acp_log() if "model" in e] == ["fake-default", "claude-review-model"]
    assert review.output.startswith("fake-acp[claude-review-model]")


def test_api_executor_builds_real_sdk_agent_without_credentials(mixed_config, monkeypatch):
    from openhands.sdk import Agent

    monkeypatch.setenv("INTERNAL_LLM_API_KEY", "placeholder")
    cfg = load_config(mixed_config)
    agent = ApiExecutor("internal", cfg.profiles["internal"]).build_agent("override-model")
    assert isinstance(agent, Agent)
    assert agent.llm.model == "override-model"
    assert agent.llm.base_url == "https://llm.internal.example/v1"


def test_role_model_override_wins_over_profile(mixed_config):
    cfg = load_config(mixed_config)
    assert cfg.projects["demo"].roles["review"].model == "claude-review-model"
    assert cfg.projects["demo"].roles["implement"].model is None
