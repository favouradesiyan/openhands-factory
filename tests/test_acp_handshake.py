"""Real SDK ACPAgent against the local fixture subprocess (no provider, no login)."""

import pytest

from conftest import fixture_command
from oh_factory.config import AcpProfile
from oh_factory.errors import StageBlocked
from oh_factory.executors import AcpExecutor


def _executor(*extra, provider="claude-code", **kw):
    prof = AcpProfile(kind="acp", provider=provider, command=fixture_command(*extra),
                      startup_timeout=30, **kw)
    return AcpExecutor("fixture", prof)


def test_handshake_and_prompt_roundtrip(tmp_path, acp_log):
    seen = []
    result = _executor().run_stage("hello fixture", tmp_path, None, seen.append)

    methods = [e["method"] for e in acp_log() if "method" in e]
    assert methods[:2] == ["initialize", "session/new"]
    assert "session/prompt" in methods
    assert "hello fixture" in result.output
    assert result.output.startswith("fake-acp[")
    assert seen == [result.conversation_id]


def test_each_stage_gets_a_fresh_conversation(tmp_path, acp_log):
    ex = _executor()
    a = ex.run_stage("one", tmp_path, None, lambda c: None)
    b = ex.run_stage("two", tmp_path, None, lambda c: None)
    assert a.conversation_id != b.conversation_id
    assert [e["method"] for e in acp_log() if e.get("method") == "session/new"] == [
        "session/new"
    ] * 2


def test_model_override_reaches_the_agent():
    agent = _executor(model="profile-model").build_agent("role-model")
    assert agent.acp_model == "role-model"
    assert _executor(model="profile-model").build_agent(None).acp_model == "profile-model"


def test_provider_not_signed_in_blocks_with_actionable_error(tmp_path, acp_log):
    with pytest.raises(StageBlocked) as e:
        _executor("--auth-required", provider="codex").run_stage(
            "x", tmp_path, None, lambda c: None
        )
    assert e.value.code == "ACPAuthRequired"
    assert "not signed in" in str(e.value)


def test_missing_binary_blocks(tmp_path):
    prof = AcpProfile(kind="acp", provider="codex", command=["/no/such/acp-binary"],
                      startup_timeout=10)
    with pytest.raises(StageBlocked) as e:
        AcpExecutor("x", prof).run_stage("x", tmp_path, None, lambda c: None)
    assert e.value.code == "ACPSpawnError"


def test_expired_login_mid_turn_is_actionable(tmp_path):
    with pytest.raises(StageBlocked) as e:
        _executor("--prompt-auth-error", provider="codex").run_stage(
            "x", tmp_path, None, lambda c: None
        )
    assert e.value.code == "ACPAuthRequired"
    assert "codex login" in str(e.value)


def test_stalled_prompt_is_blocked_not_completed(tmp_path):
    ex = _executor("--hang", prompt_timeout=3)
    with pytest.raises(StageBlocked) as e:
        ex.run_stage("x", tmp_path, None, lambda c: None)
    assert "not finished" in str(e.value)


def test_conversation_is_persisted_for_evidence(tmp_path):
    result = _executor().run_stage("hi", tmp_path, None, lambda c: None,
                                   persistence_dir=tmp_path / "conv")
    assert result.evidence["persistence_dir"] == str(tmp_path / "conv")
    assert any((tmp_path / "conv").iterdir())


def test_custom_key_variable_is_mapped_to_the_providers_expected_name():
    prof = AcpProfile(kind="acp", provider="claude-code", auth="api_key",
                      api_key_env="ORG_CLAUDE_KEY")
    secrets = AcpExecutor("c", prof, env={"ORG_CLAUDE_KEY": "org-secret"}).secrets()
    assert secrets == {"ANTHROPIC_API_KEY": "org-secret"}
