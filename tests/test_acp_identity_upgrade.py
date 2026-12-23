"""Old SDK-echoed identities cannot become verified by retrying or changing profiles."""
import json

import pytest

from conftest import reconcile_manual
from oh_factory.config import FactoryConfig
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked, StateReconciliationError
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
    before = store.manual_snapshot("j")
    with pytest.raises(StageBlocked) as error:
        Coordinator(cfg, store, no_agent, skip_preflight=True).run_job("demo", "j", "task")
    assert error.value.code == "ModelIdentityMissing"
    assert store.manual_snapshot("j") == before
    store.reconcile_model_identity("j")
    row = store.stages("j")[0]
    assert row.output == "saved output" and row.attempts == 1
    assert store.contributing_models("j", "implement") == ["old-alias", None]
    assert store.attempt_log("j", "implement")[:len(history)] == history


def test_raw_retry_cannot_bless_legacy_partial_author(tmp_path, acp_log):
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    seed(store)
    legacy_attempt(store, status="blocked")
    partial = tmp_path / "manual" / "retained.txt"
    partial.write_text("old author work")
    reconcile_manual(cfg, store)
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



def test_unleased_reconciliation_failure_never_changes_live_owner_state(tmp_path):
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    seed(store)
    store.start_attempt("j", "implement")
    assert store.claim("j", "live-owner", 60)
    before = {table: list(map(tuple, store.db.execute(f"SELECT * FROM {table}")))
              for table in ("stages", "runs", "attempts", "stage_events", "leases")}
    with pytest.raises(StageBlocked) as failure:
        Coordinator(cfg, store, skip_preflight=True).execute_stage("demo", "j", "implement", "task", tmp_path)
    assert failure.value.code == "LeaseLost"
    assert before == {table: list(map(tuple, store.db.execute(f"SELECT * FROM {table}"))) for table in before}


def test_oldest_schema_open_changes_no_existing_values_or_run_history(tmp_path):
    import sqlite3
    from test_legacy_contributors import legacy_database
    path = tmp_path / "old.db"
    legacy_database(path)
    with sqlite3.connect(path) as db:
        columns = [r[1] for r in db.execute("PRAGMA table_info(stages)")]
        before = list(db.execute(f"SELECT {','.join(columns)} FROM stages"))
        history = {name: list(db.execute(f"SELECT * FROM {name}"))
                   for name in ("jobs", "runs", "attempts", "stage_events")}
    StateStore(path).close()
    with sqlite3.connect(path) as db:
        assert list(db.execute(f"SELECT {','.join(columns)} FROM stages")) == before
        assert history == {name: list(db.execute(f"SELECT * FROM {name}")) for name in history}
    store = StateStore(path)
    store.reconcile_model_identity("j")
    assert store.contributing_models("j", "implement") == [None]
    assert store.stages("j")[0].configured_model == "primary-model"
    store.seed_job("new", "demo", "task", [dict(stage="implement", role="implement", profile="primary")])
    assert store.db.execute("SELECT legacy_requested_model FROM stages WHERE job_id='new'").fetchone()[0] == 0


def test_proven_api_auth_rejection_does_not_add_unknown_author(tmp_path, monkeypatch):
    from litellm.exceptions import AuthenticationError
    from test_api_fallback import setup, response, ApiConversation
    cfg, store, coordinator = setup(tmp_path, monkeypatch, lambda **kw: response("first"))
    with monkeypatch.context() as patch:
        def reject(self):
            raise AuthenticationError("fixture rejected", llm_provider="openai", model="first")
        patch.setattr(ApiConversation, "run", reject)
        first = coordinator.run_job("demo", "j", "task")[0]
    assert first.error_code == "ApiAuthRequired" and json.loads(first.models) == []
    reconcile_manual(cfg, store)
    assert coordinator.run_job("demo", "j", "task")[0].status == "completed"
    with store.db:
        store.db.execute("UPDATE stages SET identity_version=0")
    before = store.attempt_log("j", "implement")
    assert coordinator.run_job("demo", "j", "task")[0].status == "completed"
    assert store.contributing_models("j", "implement") == ["first"]
    assert store.attempt_log("j", "implement") == before


def test_baseline_proof_uses_only_history_through_capture(tmp_path):
    store = StateStore(tmp_path / "state.db")
    seed(store)
    legacy_attempt(store, executor="api:primary")
    with store.db:
        store.db.execute("INSERT INTO stage_baselines VALUES ('j','implement','saved-sha','[\"old-alias\"]',1)")
    legacy_attempt(store, executor="acp:primary", status="blocked")
    before = store.attempt_log("j", "implement")
    store.reconcile_model_identity("j")
    assert store.contributing_models("j", "implement") == ["old-alias", None]
    assert json.loads(store.db.execute("SELECT models FROM stage_baselines").fetchone()[0]) == ["old-alias"]
    assert store.attempt_log("j", "implement") == before and store.stages("j")[0].attempts == 2



def test_future_review_discard_cannot_contaminate_an_earlier_baseline(tmp_path):
    store = StateStore(tmp_path / "state.db")
    seed(store, "diff_reviewer", "diff_reviewer")
    for attempt, model in enumerate(("first", "second", "third"), 1):
        store.start_attempt("j", "diff_reviewer")
        store.stage_metadata("j", "diff_reviewer", {"model": model})
        store.complete("j", "diff_reviewer", "approved", {"executor": "api:reviewer",
                       "usage": {"model": model, "models": [model]}})
        if attempt == 1:
            with store.db:
                store.db.execute("INSERT INTO stage_baselines VALUES ('j','diff_reviewer','saved-sha','[\"first\"]',1)")
    store.save_delivery("j", {"repairs": [{"receipt": "r", "prior_review_evidence": "j:diff_reviewer:2"}],
                              "feedback_receipts": {"r": {"status": "repaired"}}})
    with store.db:
        store.db.execute("UPDATE stages SET identity_version=0,models='[\"third\"]'")
    store.reconcile_model_identity("j")
    assert store.contributing_models("j", "diff_reviewer") == ["third"]
    assert json.loads(store.db.execute("SELECT models FROM stage_baselines").fetchone()[0]) == ["first"]


def test_lock_timeout_before_ownership_does_not_write_terminal_state(tmp_path, monkeypatch):
    import sqlite3
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    seed(store)
    store.start_attempt("j", "implement")
    assert store.claim("j", "live-owner", 60)
    tables = ("stages", "runs", "attempts", "stage_events", "leases")
    before = {t: list(map(tuple, store.db.execute(f"SELECT * FROM {t}"))) for t in tables}
    store.db.execute("PRAGMA busy_timeout=1")
    monkeypatch.setattr(store, "block_run", lambda *args, **kwargs: pytest.fail("unowned terminal write"))
    coordinator = Coordinator(cfg, store, skip_preflight=True)
    with sqlite3.connect(cfg.state_db) as owner:
        owner.execute("BEGIN EXCLUSIVE")
        with pytest.raises(StateReconciliationError, match="locked") as failure:
            coordinator.execute_stage("demo", "j", "implement", "task", tmp_path)
        assert isinstance(failure.value.__cause__, sqlite3.OperationalError)
    assert before == {t: list(map(tuple, store.db.execute(f"SELECT * FROM {t}"))) for t in tables}


@pytest.mark.parametrize("code,model", [("ACPAuthRequired", None), ("ModelMismatch", "fake-default")])
def test_parent_acp_pre_prompt_receipt_keeps_empty_contribution(tmp_path, code, model):
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    seed(store)
    store.start_attempt("j", "implement")
    # Receipt shape produced by fbd797 before a prompt, including the mismatch's
    # reported default model but explicitly empty contribution ledger.
    store.stage_metadata("j", "implement", {"model": model, "models": [], "contributed": False})
    store.block("j", "implement", code, "parent failure")
    with store.db:
        store.db.execute("UPDATE stages SET identity_version=0")
    history = store.attempt_log("j", "implement")
    store.reconcile_model_identity("j")
    assert store.contributing_models("j", "implement") == []
    assert store.attempt_log("j", "implement") == history
    reconcile_manual(cfg, store)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "completed" and json.loads(row.models) == ["primary-model"]


def test_parent_server_default_is_not_backfilled_as_operator_request(tmp_path):
    path = tmp_path / "state.db"
    store = StateStore(path)
    store.seed_job("j", "demo", "task", [dict(stage="implement", role="implement", profile="primary", model=None)])
    store.start_attempt("j", "implement")
    store.stage_metadata("j", "implement", {"model": "fake-default"})
    store.complete("j", "implement", "output", {"executor": "acp:primary", "requested_model": None,
                   "usage": {"model": "fake-default", "models": ["fake-default"]}})
    with store.db:
        store.db.execute("UPDATE stages SET identity_version=0")
    store.close()
    StateStore(path).close()
    store = StateStore(path)
    store.reconcile_model_identity("j")
    assert store.stages("j")[0].configured_model is None
    assert store.contributing_models("j", "implement") == ["fake-default", None]


@pytest.mark.parametrize("failure_kind", ["lock", "lease"])
def test_run_job_propagates_reconciliation_failure_without_terminal_writes(tmp_path, monkeypatch, failure_kind):
    import sqlite3
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    seed(store)
    store.db.execute("PRAGMA busy_timeout=1")
    reconcile = store.reconcile_model_identity
    calls, snapshots = [], []
    tables = ("stages", "runs", "attempts", "stage_events", "leases")
    def second_owner(job, **kwargs):
        calls.append(job)
        if len(calls) == 1:
            return reconcile(job, **kwargs)
        other = StateStore(cfg.state_db)
        other.release("j", kwargs["lease"].owner)
        assert other.claim("j", "owner", 60)
        with other.db:
            other.db.execute("UPDATE stages SET status='running', attempts=1 WHERE job_id='j'")
        snapshots.append({t: list(map(tuple, other.db.execute(f"SELECT * FROM {t}"))) for t in tables})
        try:
            with other.db:
                if failure_kind == "lock":
                    other.db.execute("BEGIN EXCLUSIVE")
                return reconcile(job, **kwargs)
        finally:
            other.close()
    monkeypatch.setattr(store, "reconcile_model_identity", second_owner)
    for name in ("block", "block_run", "finish_run"):
        monkeypatch.setattr(store, name, lambda *a, **k: pytest.fail("unowned terminal write"))
    expected = StateReconciliationError if failure_kind == "lock" else StageBlocked
    with pytest.raises(expected) as failure:
        Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")
    if failure_kind == "lock":
        assert isinstance(failure.value.__cause__, sqlite3.OperationalError)
    else:
        assert failure.value.code == "LeaseLost"
    assert snapshots[0] == {t: list(map(tuple, store.db.execute(f"SELECT * FROM {t}"))) for t in tables}


def test_delivery_recorder_does_not_turn_reconciliation_failure_into_stage_failure():
    from oh_factory.delivery import Delivery
    from types import SimpleNamespace
    delivery = object.__new__(Delivery)
    lease = SimpleNamespace(check=lambda: pytest.fail("reconciliation must propagate before writes"))
    error = StateReconciliationError("unadopted state")
    with pytest.raises(StateReconciliationError) as failure:
        delivery._record_failure("j", {}, lease, error)
    assert failure.value is error
