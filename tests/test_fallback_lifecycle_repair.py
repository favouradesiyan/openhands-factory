"""Regression boundaries for retained work, provider failures and owned settlement."""
import json

import pytest
from litellm.exceptions import AuthenticationError

from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.executors import StageResult
from oh_factory.fallback import ProviderFailure
from oh_factory.scm import git
from oh_factory.state import StateStore
from test_api_fallback import ApiConversation, response, setup
from test_delivery import delivery
from test_fallback import config
from test_feedback import finding, publish


def seed(store, stage="implement"):
    store.seed_job("j", "demo", "task", [{"stage": stage, "role": stage, "profile": "primary"}])


def test_unknown_failed_executor_is_preserved_across_successful_fallback(tmp_path):
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)

    def factory(name, *unused):
        class Executor:
            def run_stage(self, prompt, workspace, model, *unused):
                if name == "primary":
                    (workspace / "partial.txt").write_text("unknown author")
                    raise ProviderFailure("quota", "UsageLimit")
                return StageResult("next", "ok", {}, {"model": model})
        return Executor()

    coordinator = Coordinator(cfg, store, factory, skip_preflight=True)
    assert coordinator.run_job("demo", "j", "task")[0].status == "completed"
    assert store.contributing_models("j", "implement") == [None, "fallback-model"]
    seed(store, "review")
    with pytest.raises(StageBlocked, match="author has missing"):
        coordinator.execute_stage("demo", "j", "review", "review", tmp_path,
            independent_from=store.contributing_models("j", "implement"), require_independent=True)
    assert (tmp_path / "partial.txt").read_text() == "unknown author"


@pytest.mark.parametrize("discarded", [False, True])
def test_upgrade_reconciles_populated_legacy_ledger_and_later_baseline(tmp_path, discarded):
    path = tmp_path / "old.db"
    store = StateStore(path)
    seed(store, "diff_reviewer")
    # Reproduce 56dfeb5's NULL-at-retry ledger, already opened by e6767de (which
    # added captured_attempt but did not reconcile the populated ledger).
    with store.db:
        store.db.execute("PRAGMA user_version=0")
        store.db.execute("UPDATE stages SET attempts=3,status='completed',identity_version=0,models='[\"retry\"]'")
        store.db.execute("INSERT INTO stage_events(job_id,stage,attempt,event,data,at)"
                         " VALUES ('j','diff_reviewer',2,'started',?,1)", (json.dumps({"models": None}),))
        store.db.execute("INSERT INTO stage_baselines(job_id,stage,sha,models,captured_attempt)"
                         " VALUES ('j','diff_reviewer','sha','[\"retry\"]',3)")
    store.complete("j", "diff_reviewer", "approved", {"executor": "api:reviewer",
                   "usage": {"models": ["retry"], "model": "retry"}})
    if discarded:
        store.save_delivery("j", {"repairs": [{"receipt": "r", "prior_review_evidence": "j:diff_reviewer:2"}],
                                  "feedback_receipts": {"r": {"status": "repaired"}}})
    store.close()
    for _ in range(2):
        store = StateStore(path)
        store.reconcile_model_identity("j")
        expected = ["retry"] if discarded else ["retry", None]
        assert store.contributing_models("j", "diff_reviewer") == expected
        assert json.loads(store.db.execute("SELECT models FROM stage_baselines").fetchone()[0]) == expected
        store.close()


@pytest.fixture
def reset_workspace(tmp_path, monkeypatch):
    for key, value in {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test",
                       "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.test"}.items():
        monkeypatch.setenv(key, value)
    ws = tmp_path / "workspace"
    ws.mkdir()
    git(ws, "init", "-b", "main")
    (ws / "entry").write_text("tracked baseline")
    (ws / ".gitignore").write_text("*.pyc\n")
    git(ws, "add", ".")
    git(ws, "commit", "-m", "test: baseline")
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    seed(store)
    coordinator = Coordinator(cfg, store, skip_preflight=True)
    coordinator._baseline("j", "implement", ws, restore=False)
    return ws, store, coordinator


@pytest.mark.parametrize("nested", [False, True])
def test_reset_never_overwrites_unverified_directory_at_baseline_file(reset_workspace, nested):
    ws, store, coordinator = reset_workspace
    (ws / "entry").unlink()
    (ws / "entry").mkdir()
    if nested:
        git(ws / "entry", "init")
    (ws / "entry" / "kept.pyc").write_text("retained work")
    store.start_attempt("j", "implement")
    store.stage_metadata("j", "implement", {"model": None})
    with pytest.raises(StageBlocked, match="unverified work"):
        coordinator._baseline("j", "implement", ws, restore=True)
    assert (ws / "entry" / "kept.pyc").read_text() == "retained work"
    assert not nested or (ws / "entry" / ".git").is_dir()
    assert store.contributing_models("j", "implement") == [None]


def test_reset_rejects_submodule_before_clearing_contributors(reset_workspace):
    ws, store, coordinator = reset_workspace
    sha = git(ws, "rev-parse", "HEAD")
    git(ws, "update-index", "--add", "--cacheinfo", f"160000,{sha},module")
    (ws / "module").mkdir()
    (ws / "module" / "generated.pyc").write_text("ignored submodule work")
    store.start_attempt("j", "implement")
    store.stage_metadata("j", "implement", {"model": None})
    with pytest.raises(StageBlocked, match="submodules"):
        coordinator._baseline("j", "implement", ws, restore=True)
    assert (ws / "module" / "generated.pyc").exists()
    assert store.contributing_models("j", "implement") == [None]


def test_no_turn_failure_is_atomic_before_fallback_preflight_interrupt(tmp_path, monkeypatch, acp_log):
    cfg = config(tmp_path, "--auth-required")
    store = StateStore(cfg.state_db)

    def preflight(name, *unused):
        if name == "fallback":
            # Reopen exactly after metadata settlement but before the next attempt.
            other = StateStore(cfg.state_db)
            assert other.stages("j")[0].status == "pending"
            assert other.contributing_models("j", "implement") == []
            other.close()
            raise KeyboardInterrupt
    monkeypatch.setattr("oh_factory.coordinator.check_profile", preflight)
    with pytest.raises(KeyboardInterrupt):
        Coordinator(cfg, store).run_job("demo", "j", "task")
    store.close()
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "completed"
    assert store.contributing_models("j", "implement") == ["fallback-model"]


@pytest.mark.parametrize("failure", ["enter", "exit-after-success", "exit-after-auth", "close-after-auth", "auth"])
def test_api_setup_auth_and_cleanup_keep_established_contribution(tmp_path, monkeypatch, failure):
    from contextlib import contextmanager
    from tempfile import TemporaryDirectory

    def transport(**kw):
        if "auth" in failure:
            raise AuthenticationError(message="fixture rejected key", llm_provider="openai", model="first")
        return response("first")
    cfg, store, coordinator = setup(tmp_path, monkeypatch, transport)
    cfg.profiles["first"].fallback = []

    @contextmanager
    def directory(**kwargs):
        if failure == "enter":
            raise PermissionError("fixture directory creation")
        with TemporaryDirectory(**kwargs) as path:
            try:
                yield path
            finally:
                if failure.startswith("exit"):
                    raise PermissionError("fixture directory cleanup")
    with monkeypatch.context() as patch:
        patch.setattr("oh_factory.executors.TemporaryDirectory", directory)
        if failure == "close-after-auth":
            def close(self):
                raise RuntimeError("fixture conversation cleanup")
            patch.setattr(ApiConversation, "close", close)
        row = coordinator.run_job("demo", "j", "task")[0]
    assert row.status == "blocked"
    expected = ["first"] if failure == "exit-after-success" else []
    assert store.contributing_models("j", "implement") == expected
    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", lambda **kw: response("first"))
    assert coordinator.run_job("demo", "j", "task")[0].status == "completed"
    assert store.contributing_models("j", "implement") == ["first"]


def test_rejected_api_substitution_cannot_be_laundered_by_retry(tmp_path, monkeypatch):
    cfg, store, coordinator = setup(tmp_path, monkeypatch, lambda **kw: response("substitution"))
    store.seed_job("j", "demo", "task", [{"stage": "implement", "role": "implement", "profile": "first"}])
    with pytest.raises(StageBlocked) as mismatch:
        coordinator.execute_stage("demo", "j", "implement", "review", tmp_path,
                                  independent_from=["author"], require_independent=True)
    assert mismatch.value.code == "ModelMismatch"
    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", lambda **kw: response("first"))
    with pytest.raises(StageBlocked) as retained:
        coordinator.execute_stage("demo", "j", "implement", "review", tmp_path,
                                  independent_from=["author"], require_independent=True)
    assert retained.value.code == "ModelConflict"
    assert store.contributing_models("j", "implement") == ["substitution", None, "first"]


@pytest.mark.parametrize("completed", [False, True])
def test_obsolete_finding_retires_only_unfinished_verifier(delivery, monkeypatch, completed):
    cfg, store, scm, agents, coordinator = delivery
    old = publish(delivery)
    feedback = finding(delivery)
    scm.findings = [feedback]
    original = coordinator.execute_stage

    def interrupted(*args, **kwargs):
        if ":feedback:" in args[1]:
            if completed:
                original(*args, **kwargs)
            else:
                store.start_attempt(args[1], args[2], lease=kwargs["lease"])
            raise KeyboardInterrupt
        return original(*args, **kwargs)
    monkeypatch.setattr(coordinator, "execute_stage", interrupted)
    with pytest.raises(KeyboardInterrupt):
        coordinator.submit("demo", 3, scm)
    child = f"{old['job_id']}:feedback:{feedback.key}"
    scm.findings = []
    if not completed:
        from conftest import reconcile_delivery
        reconcile_delivery(delivery)
    result = coordinator.submit("demo", 3, scm)
    assert result["status"] == "published"
    expected = "completed" if completed else "blocked"
    assert store.stages(child)[0].status == expected
    assert store.db.execute("SELECT status FROM runs WHERE job_id=?", (child,)).fetchone()[0] == expected


def test_verifier_finish_checks_parent_lease_in_write_transaction(delivery, monkeypatch):
    cfg, store, scm, agents, coordinator = delivery
    old = publish(delivery)
    feedback = finding(delivery)
    scm.findings = [feedback]
    finish = store.finish_run

    def expire_before_write(job, *args, **kwargs):
        if ":feedback:" in job:
            with store.db:
                store.db.execute("UPDATE leases SET expires=0 WHERE job_id=?", (old["job_id"],))
        return finish(job, *args, **kwargs)
    monkeypatch.setattr(store, "finish_run", expire_before_write)
    with pytest.raises(StageBlocked, match="lease ownership lost"):
        coordinator.submit("demo", 3, scm)
    child = f"{old['job_id']}:feedback:{feedback.key}"
    assert store.db.execute("SELECT status FROM runs WHERE job_id=?", (child,)).fetchone()[0] == "running"
    assert scm.pushes == 1
