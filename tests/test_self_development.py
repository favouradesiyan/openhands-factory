"""Exercise the shipped self-development policy through the existing Delivery gates."""
from pathlib import Path

import pytest

from test_initial_repair import initial
from test_delivery import delivery, submit
from oh_factory.config import load_config
from oh_factory.coordinator import Coordinator
from oh_factory.fallback import ProviderFailure
from oh_factory.state import StateStore

TEMPLATE = Path(__file__).resolve().parents[1] / "examples/self-development.toml"


@pytest.fixture
def self_delivery(initial):
    delivery, prompts, observed_factory = initial
    cfg, store, scm, agents, _ = delivery
    template = load_config(TEMPLATE)
    project = template.projects["self"]
    # Only sandbox location/SCM identity/checks change; keep the shipped roles and policy.
    project.workspace = cfg.projects["demo"].workspace
    project.repo = cfg.projects["demo"].repo
    project.ready_label = cfg.projects["demo"].ready_label
    project.checks = cfg.projects["demo"].checks
    cfg.projects["demo"] = project
    cfg.profiles = template.profiles

    def factory_for(active_store):
        def factory(name, profile, env):
            role = next(row.role for row in active_store.stages("demo:issue-3") if row.status == "running")
            return observed_factory(role, profile, env)
        return factory

    coordinator = Coordinator(cfg, store, factory_for(store), skip_preflight=True)
    return (cfg, store, scm, agents, coordinator), prompts, factory_for


def test_template_selects_delivery_gates_and_requested_chain():
    cfg = load_config(TEMPLATE)
    project = cfg.projects["self"]
    assert project.scm == "github" and project.publication == "dry-run"
    assert project.initial_max_repairs == 5
    assert [s.name for s in project.stages] == ["planner", "plan_reviewer", "implementer", "diff_reviewer"]
    for name, role in project.roles.items():
        chain = cfg.profile_chain(role.profile, role.fallback)
        primary = "sonnet" if name.endswith("reviewer") else "opus"
        assert [cfg.profiles[name].model for name in chain] == [primary, "gpt-6.3-astra", "gpt-6.2-sol"]
        command = cfg.profiles[role.profile].argv
        assert "ANTHROPIC_DEFAULT_OPUS_MODEL=claude-opus-5-6" in command
        assert "ANTHROPIC_DEFAULT_SONNET_MODEL=claude-sonnet-5-6" in command
        assert "CLAUDE_CODE_EXECUTABLE=/absolute/path/to/claude" in command
        assert command[-1] == "@agentclientprotocol/claude-agent-acp@0.116.0"
    for profile in ("codex-astra", "codex-sol"):
        assert cfg.profiles[profile].argv == [
            "/usr/bin/env", "CODEX_PATH=/absolute/path/to/codex",
            "/absolute/path/to/node", "/absolute/path/to/codex-acp/dist/index.js",
        ]


def test_rejected_plan_cannot_reach_implementation_or_publication(self_delivery):
    delivery, _, _ = self_delivery
    _, store, scm, agents, _ = delivery
    agents.replies["plan_reviewer"] = "Acceptance criterion is missing.\nVERDICT: REJECT"
    result = submit(delivery)
    assert result["status"] == "blocked"
    assert len(result["initial_repair"]["receipts"]) == 5
    assert "implementer" not in agents.calls and "diff_reviewer" not in agents.calls
    assert not store.circuits()  # A substantive rejection is not a provider outage.
    assert scm.pushes == scm.creates == 0


def test_feedback_repair_keeps_exact_commit_gate_and_restart_deduplication(self_delivery):
    delivery, prompts, factory_for = self_delivery
    cfg, store, scm, agents, _ = delivery
    def review(_):
        if agents.calls.count("plan_reviewer") == 1:
            scm.base_heads["main"] = "f" * 40  # Another independent delivery advanced main.
        agents.replies["plan_reviewer"] = ("Specify the answer file.\nVERDICT: REJECT"
            if agents.calls.count("plan_reviewer") == 1 else "VERDICT: APPROVE")
    agents.hooks["plan_reviewer"] = review
    result = submit(delivery)
    assert result["status"] == "dry-run"
    assert agents.calls[:4] == ["planner", "plan_reviewer", "planner", "plan_reviewer"]
    assert "Specify the answer file." in [p for role, p in prompts if role == "planner"][-1]
    assert len(result["initial_repair"]["receipts"]) == 1
    assert result["base_sha"] != scm.base_heads["main"]  # Preserve the pinned ordinary issue snapshot.
    rows = {r.role: r for r in store.stages(result["job_id"])}
    assert rows["plan_reviewer"].model == rows["diff_reviewer"].model == "sonnet"
    assert rows["implementer"].model == "opus"
    assert rows["diff_reviewer"].input_sha == result["checks"]["sha"] == result["reviewed_sha"]
    assert scm.pushes == scm.creates == 0
    cfg.projects["demo"].publication = "enabled"  # Explicit supervised publication after dry-run.
    store.close()
    store = StateStore(cfg.state_db)
    resumed = Coordinator(cfg, store, factory_for(store), skip_preflight=True)
    published = resumed.submit("demo", 3, scm)
    assert published["status"] == "published" and scm.creates == 1
    assert scm.draft.sha == result["reviewed_sha"]
    calls = list(agents.calls)
    resumed.submit("demo", 3, scm)
    assert scm.creates == 1 and agents.calls == calls


@pytest.mark.parametrize("failure", ["checks", "diff_reviewer"])
def test_failed_checks_or_rejected_diff_cannot_publish(self_delivery, failure):
    delivery, _, _ = self_delivery
    cfg, _, scm, agents, _ = delivery
    cfg.projects["demo"].publication = "enabled"
    if failure == "checks":
        cfg.projects["demo"].checks = ["exit 1"]
    else:
        agents.replies["diff_reviewer"] = "The implementation is incorrect.\nVERDICT: REJECT"
    result = submit(delivery)
    assert result["status"] == "blocked"
    assert scm.pushes == scm.creates == 0
    if failure == "checks":
        assert "diff_reviewer" not in agents.calls


@pytest.mark.parametrize("sonnet_unavailable", [False, True])
def test_cooldown_survives_restart_and_keeps_independent_fallbacks(self_delivery, monkeypatch, sonnet_unavailable):
    delivery, _, factory_for = self_delivery
    cfg, store, scm, agents, _ = delivery
    delegate = factory_for(store)
    selected = []
    def unavailable(name, profile, env):
        selected.append(name)
        if name == "claude-opus" or (sonnet_unavailable and name == "claude-sonnet"):
            failure = ProviderFailure("Fixture pre-dispatch limit", "UsageLimit")
            failure.stage_metadata = {"contributed": False}
            raise failure
        return delegate(name, profile, env)
    original = store.fallback
    def crash_after_cooldown(*args, **kwargs):
        original(*args, **kwargs)
        if store.circuit("claude-opus"):
            raise KeyboardInterrupt
    monkeypatch.setattr(store, "fallback", crash_after_cooldown)
    with pytest.raises(KeyboardInterrupt):
        Coordinator(cfg, store, unavailable, skip_preflight=True).submit("demo", 3, scm)
    assert selected == ["claude-opus"] and not agents.calls
    store.close()
    store = StateStore(cfg.state_db)
    assert store.circuit("claude-opus")
    delegate = factory_for(store)
    selected.clear()
    result = Coordinator(cfg, store, unavailable, skip_preflight=True).submit("demo", 3, scm)
    assert result["status"] == "dry-run", result.get("error")
    assert not result["initial_repair"]["receipts"]
    rows = {row.role: row for row in store.stages(result["job_id"])}
    assert rows["planner"].model == rows["implementer"].model == "gpt-6.3-astra"
    reviewer = "gpt-6.2-sol" if sonnet_unavailable else "sonnet"
    assert rows["plan_reviewer"].model == rows["diff_reviewer"].model == reviewer
    assert "claude-opus" not in selected
    assert bool(store.circuit("claude-sonnet")) == sonnet_unavailable
    assert scm.pushes == scm.creates == 0
