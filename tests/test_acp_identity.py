"""Use actual SDK/ACP messages; an accepted alias is not runtime identity proof."""
import json

import pytest

from conftest import fixture_command
from oh_factory.config import AcpProfile
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.executors import AcpExecutor
from oh_factory.state import StateStore
from test_fallback import config


@pytest.mark.parametrize("flag,code,reported", [
    ("--accepted-alias", "ModelMismatch", "fake-default"),
    ("--missing-model", "ModelIdentityMissing", None),
    ("--legacy-model", "ModelIdentityMissing", None),
    ("--pre-prompt-model-update", "ModelMismatch", "requested-alias"),
])
def test_unproven_model_blocks_before_prompt(tmp_path, acp_log, flag, code, reported):
    profile = AcpProfile(kind="acp", provider="codex", model="requested-alias",
                         command=fixture_command(flag))
    executor = AcpExecutor("probe", profile)
    with pytest.raises(StageBlocked) as failure:
        executor.run_stage("no prompt should execute", tmp_path, profile.model, lambda cid: None)
    assert failure.value.code == code
    assert failure.value.stage_metadata["model"] == reported
    assert failure.value.stage_metadata["models"] == []
    assert failure.value.stage_metadata["contributed"] is False
    assert not [entry for entry in acp_log() if entry.get("method") == "session/prompt"]


@pytest.mark.parametrize("requested", ["verified-model", None])
def test_matching_raw_identity_is_saved(tmp_path, acp_log, requested):
    profile = AcpProfile(kind="acp", provider="codex", model=requested, command=fixture_command())
    executor = AcpExecutor("probe", profile)
    result = executor.run_stage("healthy", tmp_path, requested, lambda cid: None)
    actual = requested or "fake-default"
    assert result.metadata["model"] == actual
    assert result.metadata["models"] == [actual]
    assert result.metadata["contributed"] is True
    assert result.metadata["model_identity_source"] == "acp_config_option_response"
    assert [entry["model"] for entry in acp_log() if "prompt" in entry] == [actual]


def test_raw_default_conflicting_with_author_never_prompts(tmp_path, acp_log):
    profile = AcpProfile(kind="acp", provider="codex", command=fixture_command())
    executor = AcpExecutor("probe", profile)
    executor.independent_models = {"fake-default"}
    with pytest.raises(StageBlocked) as failure:
        executor.run_stage("review", tmp_path, None, lambda cid: None)
    assert failure.value.code == "ModelConflict"
    assert failure.value.stage_metadata["contributed"] is False
    assert not [entry for entry in acp_log() if "prompt" in entry]


@pytest.mark.parametrize("flag,code,changed", [
    ("--changed-model-update", "ModelMismatch", "other-model"),
    ("--unknown-model-update", "ModelIdentityMissing", None),
    ("--removed-model-update", "ModelIdentityMissing", None),
])
def test_in_turn_identity_changes_cannot_produce_approval(tmp_path, acp_log, flag, code, changed):
    cfg = config(tmp_path, flag)
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "blocked" and row.error_code == code
    assert set(json.loads(row.models)) == {"primary-model", changed}
    assert not store.circuits()  # Identity failures are not availability failures.
    assert len([entry for entry in acp_log() if "prompt" in entry]) == 1


def test_pre_prompt_quota_error_keeps_fallback_and_empty_author_ledger(tmp_path, acp_log):
    cfg = config(tmp_path, "--verify-usage-limit")
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "completed" and row.profile == "fallback"
    assert json.loads(row.models) == ["fallback-model"]
    assert store.circuit("primary")
    assert [entry["model"] for entry in acp_log() if "prompt" in entry] == ["fallback-model"]


def test_final_checkpoint_does_not_replace_provider_quota_error(tmp_path, monkeypatch):
    monkeypatch.setattr("openhands.sdk.agent.acp_agent.time.sleep", lambda delay: None)
    profile = AcpProfile(kind="acp", provider="codex", model="primary-model",
                         command=fixture_command("--usage-limit"))
    executor = AcpExecutor("probe", profile)
    calls = []
    def checkpoint(data):
        calls.append(data)
        if len(calls) == 2:
            raise OSError("temporary checkpoint failure")
    executor.on_metadata = checkpoint
    with pytest.raises(Exception) as failure:
        executor.run_stage("quota", tmp_path, profile.model, lambda cid: None)
    assert failure.value.code == "UsageLimit"
    assert failure.value.stage_metadata["models"] == ["primary-model"]
    assert len(calls) == 2


def test_update_immediately_after_selection_response_cannot_approve(tmp_path, acp_log):
    cfg = config(tmp_path, "--post-selection-model-update")
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "blocked" and row.error_code == "ModelMismatch"
    if any("prompt" in entry for entry in acp_log()):
        assert "other-model" in json.loads(row.models)
    assert not store.circuits()


def test_identity_violation_is_not_reclassified_as_quota_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr("openhands.sdk.agent.acp_agent.time.sleep", lambda delay: None)
    cfg = config(tmp_path, "--changed-model-update", "--usage-limit")
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "blocked" and row.error_code == "ModelMismatch"
    assert row.profile == "primary" and row.attempts == 1
    assert set(json.loads(row.models)) == {"primary-model", "other-model"}
    assert not store.circuits()
