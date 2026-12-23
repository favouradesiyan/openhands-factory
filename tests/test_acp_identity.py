"""Use actual SDK/ACP messages; an accepted alias is not runtime identity proof."""
import json

import pytest

from conftest import fixture_command, reconcile_manual
from oh_factory.config import AcpProfile
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.executors import AcpExecutor
from oh_factory.state import StateStore
from test_fallback import config


@pytest.mark.parametrize("flag,code,reported", [
    ("--accepted-alias", "ModelMismatch", "fake-default"),
    ("--missing-model", "ModelIdentityMissing", None),
    ("--malformed-selection", "ModelIdentityMissing", None),
    ("--duplicate-selection", "ModelIdentityMissing", None),
    ("--malformed-duplicate-selection", "ModelIdentityMissing", None),
    ("--conflicting-model-alias-selection", "ModelIdentityMissing", None),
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
    assert row.error_code == "UsageLimit" and json.loads(row.models) == []
    assert not [e for e in acp_log() if "prompt" in e]
    reconcile_manual(cfg, store)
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
        if len(calls) == 1:
            raise OSError("temporary checkpoint failure")
    executor.on_metadata = checkpoint
    with pytest.raises(Exception) as failure:
        executor.run_stage("quota", tmp_path, profile.model, lambda cid: None)
    assert failure.value.code == "UsageLimit"
    assert failure.value.stage_metadata["models"] == ["primary-model"]
    assert len(calls) == 1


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


@pytest.mark.parametrize("flag", ["--blank-model-update", "--malformed-model-update", "--malformed-model-value",
                                  "--malformed-session-id", "--snake-model-update"])
def test_unknown_raw_update_remains_unknown_after_healthy_retry(tmp_path, acp_log, flag):
    cfg = config(tmp_path, flag, "--partial-work")
    store = StateStore(cfg.state_db)
    coordinator = Coordinator(cfg, store, skip_preflight=True)
    first = coordinator.run_job("demo", "j", "task")[0]
    assert first.status == "blocked" and first.error_code == "ModelIdentityMissing"
    assert json.loads(first.models) == ["primary-model", None]
    cfg.profiles["primary"].command = fixture_command()
    reconcile_manual(cfg, store)
    second = coordinator.run_job("demo", "j", "task")[0]
    assert second.status == "completed" and json.loads(second.models) == ["primary-model", None]
    assert (tmp_path / "manual" / "partial.txt").read_text() == "retained partial work\n"
    store.seed_job("j", "demo", "task", [dict(stage=name, role=name, profile="fallback")
                                           for name in ("implement", "review")])
    with pytest.raises(StageBlocked) as failure:
        coordinator.execute_stage("demo", "j", "review", "review", tmp_path,
                                  independent_from=["primary-model"], require_independent=True)
    assert failure.value.code == "ModelIdentityMissing"
    assert len([e for e in acp_log() if "prompt" in e]) == 2


def test_sdk_retry_never_prompts_observed_excluded_model(tmp_path, acp_log, monkeypatch):
    monkeypatch.setattr("openhands.sdk.agent.acp_agent.time.sleep", lambda delay: None)
    profile = AcpProfile(kind="acp", provider="codex", model="primary-model",
                         command=fixture_command("--changed-model-update", "--usage-limit"))
    executor = AcpExecutor("probe", profile)
    executor.independent_models = {"other-model"}
    with pytest.raises(StageBlocked) as failure:
        executor.run_stage("review", tmp_path, profile.model, lambda cid: None)
    assert failure.value.code == "ModelMismatch"
    assert [e["model"] for e in acp_log() if "prompt" in e] == ["primary-model"]


def test_preselection_notification_cannot_be_hidden_by_quota(tmp_path, acp_log):
    cfg = config(tmp_path, "--pre-prompt-model-update", "--verify-usage-limit")
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "blocked" and row.error_code == "ModelMismatch"
    assert row.attempts == 1 and not store.circuits() and json.loads(row.models) == []
    assert not [e for e in acp_log() if "prompt" in e]


def test_selection_transient_requires_drain_before_fallback(tmp_path, acp_log, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda delay: None)
    cfg = config(tmp_path, "--verify-transient")
    cfg.profiles["primary"].num_retries = 2
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "blocked" and row.attempts == 1
    assert not [e for e in acp_log() if "prompt" in e]
    reconcile_manual(cfg, store)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "completed" and row.profile == "fallback"
    assert row.attempts == 2
    assert [e["model"] for e in acp_log() if "prompt" in e] == ["fallback-model"]
    assert json.loads(row.models) == ["fallback-model"]
    assert len([r for r in store.attempt_log("j", "implement") if r["outcome"] == "retry"]) == 0


def test_provider_prefix_conflict_blocks_before_inference(tmp_path, acp_log):
    profile = AcpProfile(kind="acp", provider="codex", model="primary-model", command=fixture_command())
    executor = AcpExecutor("probe", profile)
    executor.independent_models = {"openai/primary-model"}
    with pytest.raises(StageBlocked) as failure:
        executor.run_stage("review", tmp_path, profile.model, lambda cid: None)
    assert failure.value.code == "ModelConflict"
    assert not [e for e in acp_log() if "prompt" in e]


@pytest.mark.parametrize("flag", ["--undiscriminated-update", "--duplicate-model-update",
                                  "--malformed-duplicate-update", "--conflicting-model-alias-update"])
def test_ambiguous_update_cannot_retry_on_excluded_author(tmp_path, acp_log, monkeypatch, flag):
    monkeypatch.setattr("openhands.sdk.agent.acp_agent.time.sleep", lambda _: None)
    cfg = config(tmp_path, flag, "--transient")
    cfg.projects["demo"].roles["review"] = cfg.projects["demo"].roles["implement"]
    store = StateStore(cfg.state_db)
    store.seed_job("j", "demo", "task", [dict(stage="review", role="review", profile="primary")])
    with pytest.raises(StageBlocked) as failure:
        Coordinator(cfg, store, skip_preflight=True).execute_stage(
            "demo", "j", "review", "review", tmp_path,
            independent_from=["other-model"], require_independent=True)
    assert failure.value.code == "ModelIdentityMissing"
    row = store.stages("j")[0]
    assert row.status == "blocked" and json.loads(row.models) == ["primary-model", None]
    assert [e["model"] for e in acp_log() if "prompt" in e] == ["primary-model"]


@pytest.mark.parametrize("author", ["primary-model", "openai/primary-model"])
def test_candidate_selection_skips_same_author_with_or_without_provider_prefix(tmp_path, acp_log, author):
    cfg = config(tmp_path)
    cfg.projects["demo"].roles["review"] = cfg.projects["demo"].roles["implement"]
    store = StateStore(cfg.state_db)
    store.seed_job("j", "demo", "task", [dict(stage="review", role="review", profile="primary")])
    row = Coordinator(cfg, store, skip_preflight=True).execute_stage(
        "demo", "j", "review", "review", tmp_path, independent_from=[author], require_independent=True)
    assert row.status == "completed" and row.profile == "fallback"
    assert [e["model"] for e in acp_log() if "prompt" in e] == ["fallback-model"]
