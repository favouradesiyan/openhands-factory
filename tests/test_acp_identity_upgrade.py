"""Old SDK-echoed identities cannot become verified by retrying or changing profiles."""
import json

import pytest

from oh_factory.config import FactoryConfig
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.state import StateStore
from test_fallback import config


def legacy_attempt(store, stage="implement", *, executor="acp:primary", status="completed", raw=False):
    store.start_attempt("j", stage)
    usage = {"model": "old-alias", "models": ["old-alias"], "contributed": True}
    if raw:
        usage["model_identity_source"] = "acp_config_option_response"
    store.stage_metadata("j", stage, usage)
    if status == "completed":
        store.complete("j", stage, "saved output", {"executor": executor, "usage": usage})
    else:
        store.block("j", stage, "UsageLimit", "legacy quota failure")
    with store.db:
        store.db.execute("UPDATE stages SET identity_version=0, model_identity_source=NULL WHERE job_id='j'")


def seed(store, stage="implement", role="implement"):
    store.seed_job("j", "demo", "task", [dict(stage=stage, role=role, profile="primary", model="old-alias")])


@pytest.mark.parametrize("current_kind", ["acp", "api"])
def test_old_completed_acp_cannot_be_cached_even_after_profile_redefinition(tmp_path, current_kind):
    cfg = config(tmp_path)
    if current_kind == "api":
        raw = cfg.model_dump()
        raw["profiles"] = {"primary": {"kind": "api", "model": "openai/new", "api_key_env": "TEST_KEY"}}
        cfg = FactoryConfig.model_validate(raw)
    store = StateStore(cfg.state_db)
    seed(store)
    legacy_attempt(store)
    history = store.attempt_log("j", "implement")
    def no_agent(*args):
        pytest.fail("An old cached stage must not start another agent automatically")
    row = Coordinator(cfg, store, no_agent, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.error_code == "ModelIdentityMissing" and row.status == "blocked"
    assert row.output == "saved output" and row.attempts == 1
    assert store.contributing_models("j", "implement") == ["old-alias", None]
    assert store.attempt_log("j", "implement")[:len(history)] == history


def test_raw_retry_cannot_bless_legacy_partial_author(tmp_path, acp_log):
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    seed(store)
    legacy_attempt(store, status="blocked")
    partial = tmp_path / "retained.txt"
    partial.write_text("old author work")
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "completed" and row.attempts == 2
    assert store.contributing_models("j", "implement") == ["old-alias", None, "primary-model"]
    assert row.model_identity_source == "acp_config_option_response"
    assert partial.read_text() == "old author work"
    store.close()
    reopened = StateStore(cfg.state_db)
    reopened.reconcile_model_identity("j")
    assert reopened.contributing_models("j", "implement") == ["old-alias", None, "primary-model"]


@pytest.mark.parametrize("executor,raw", [("api:primary", False), ("acp:primary", True)])
def test_proven_api_or_raw_protocol_history_remains_usable(tmp_path, executor, raw):
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    seed(store)
    legacy_attempt(store, executor=executor, raw=raw)
    row = Coordinator(cfg, store, lambda *args: pytest.fail("cached"), skip_preflight=True).run_job(
        "demo", "j", "task")[0]
    assert row.status == "completed" and row.attempts == 1
    assert store.contributing_models("j", "implement") == ["old-alias"]


def test_later_api_receipt_does_not_hide_earlier_acp_contribution(tmp_path):
    store = StateStore(tmp_path / "state.db")
    seed(store)
    legacy_attempt(store, status="blocked")
    legacy_attempt(store, executor="api:primary")
    store.reconcile_model_identity("j")
    assert store.contributing_models("j", "implement") == ["old-alias", None]
    assert store.stages("j")[0].attempts == 2


@pytest.mark.parametrize("captured_attempt,unknown", [(0, False), (1, True), (None, True)])
def test_old_baselines_cannot_restore_unproven_model_ids(tmp_path, captured_attempt, unknown):
    store = StateStore(tmp_path / "state.db")
    seed(store)
    legacy_attempt(store, status="blocked")
    with store.db:
        store.db.execute("INSERT INTO stage_baselines VALUES ('j','implement','saved-sha',?,?)",
                         (json.dumps(["old-alias"] if captured_attempt else []), captured_attempt))
    store.reconcile_model_identity("j")
    prior = json.loads(store.db.execute("SELECT models FROM stage_baselines").fetchone()[0])
    assert (None in prior) is unknown
    assert store.db.execute("SELECT sha FROM stage_baselines").fetchone()[0] == "saved-sha"


def test_read_only_reopen_does_not_reconcile_and_expired_owner_cannot_write(tmp_path):
    path = tmp_path / "state.db"
    store = StateStore(path)
    seed(store)
    legacy_attempt(store)
    store.close()
    store = StateStore(path)
    assert store.contributing_models("j", "implement") == ["old-alias"]
    with pytest.raises(StageBlocked, match="lease ownership lost"):
        store.reconcile_model_identity("j", lease=("j", "not-owner"))
    assert store.stages("j")[0].identity_version == 0
    assert store.contributing_models("j", "implement") == ["old-alias"]
    assert store.claim("j", "owner", 60)
    with pytest.raises(StageBlocked, match="lease ownership required"):
        store.reconcile_model_identity("j")
    assert store.stages("j")[0].identity_version == 0
    store.reconcile_model_identity("j", lease=("j", "owner"))
    assert store.contributing_models("j", "implement") == ["old-alias", None]


def test_stale_author_argument_cannot_bypass_reconciled_ledger(tmp_path):
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    store.seed_job("j", "demo", "task", [
        dict(stage=role, role=role, profile="primary", model="old-alias")
        for role in ("implement", "review")])
    legacy_attempt(store)
    with pytest.raises(StageBlocked) as failure:
        Coordinator(cfg, store, skip_preflight=True).execute_stage(
            "demo", "j", "review", "review", tmp_path,
            independent_from=["old-alias"], require_independent=True)
    assert failure.value.code == "ModelIdentityMissing"
    assert store.stages("j")[1].attempts == 0


def test_cached_legacy_review_refuses_approval_even_with_proven_author(tmp_path):
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    store.seed_job("j", "demo", "task", [
        dict(stage=role, role=role, profile="primary", model="old-alias")
        for role in ("implement", "review")])
    legacy_attempt(store, raw=True)
    legacy_attempt(store, stage="review")
    with pytest.raises(StageBlocked) as failure:
        Coordinator(cfg, store, skip_preflight=True).execute_stage(
            "demo", "j", "review", "review", tmp_path,
            independent_from=["different-proven-author"], require_independent=True)
    assert failure.value.code == "ModelIdentityMissing"
    assert store.stages("j")[1].attempts == 1
    assert store.stages("j")[1].output == "saved output"
