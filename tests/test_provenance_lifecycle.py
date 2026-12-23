"""Actual coordinator/delivery flows across setup, retry and cleanup failures."""
from pathlib import Path

import pytest

from conftest import fixture_command, reconcile_manual
from oh_factory.config import AcpProfile, ApiProfile, RoleAssignment, Stage
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.executors import AcpExecutor, ApiExecutor
from oh_factory.scm import git
from oh_factory.state import StateStore
from test_delivery import delivery, enable
from test_fallback import config, no_backoff
from test_feedback import finding, publish, repair
from test_api_fallback import ApiConversation, response, setup


@pytest.mark.parametrize("residual", ["nested-repository", "ignored-python"])
def test_incomplete_reset_cannot_discard_unknown_delivery_author(delivery, monkeypatch, residual):
    cfg, store, scm, agents, _ = delivery
    enable(delivery)
    original_author = cfg.profiles["implementer"].model
    cfg.profiles["implementer"] = AcpProfile(kind="acp", provider="codex", model=original_author,
                                              command=fixture_command(), partial_work="reset")
    cfg.profiles["diff_reviewer"].model = original_author
    interrupted = False
    for key, value in {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test",
                       "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.test"}.items():
        monkeypatch.setenv(key, value)
    original_checkout = scm.checkout

    def checkout(*args):
        original_checkout(*args)
        workspace = args[0]
        (workspace / ".gitignore").write_text("ignored.py\n")
        git(workspace, "add", ".gitignore")
        git(workspace, "commit", "-m", "fixture ignore policy")
    scm.checkout = checkout

    def factory(name, profile, env):
        nonlocal interrupted
        if name == "implementer" and not interrupted:
            class UnknownAuthor:
                def run_stage(self, prompt, workspace, *unused):
                    nonlocal interrupted
                    interrupted = True
                    if residual == "nested-repository":
                        nested = workspace / "nested"
                        nested.mkdir()
                        git(nested, "init")
                        git(nested, "config", "user.name", "Fixture")
                        git(nested, "config", "user.email", "fixture@example.test")
                        (nested / "partial.py").write_text("unknown = True\n")
                        git(nested, "add", ".")
                        git(nested, "commit", "-m", "unknown work")
                    else:
                        (workspace / "ignored.py").write_text("unknown = True\n")
                    raise KeyboardInterrupt
            return UnknownAuthor()
        return agents.factory(name, profile, env)

    with pytest.raises(KeyboardInterrupt):
        Coordinator(cfg, store, factory, skip_preflight=True).submit("demo", 3, scm)
    store.close()
    store = StateStore(cfg.state_db)
    cfg.profiles["implementer"].model = "replacement-author"
    coordinator = Coordinator(cfg, store, factory, skip_preflight=True)
    result = coordinator.submit("demo", 3, scm)
    assert result["error_code"] == "WorkspaceDrainRequired"
    # The interruption gate precedes reset; the reset guard must still retain unknown work.
    with pytest.raises(StageBlocked) as exc:
        coordinator._baseline("demo:issue-3", "implementer", Path(result["workspace"]), restore=True)
    assert exc.value.code == "DirtyWorkspace"
    assert store.contributing_models("demo:issue-3", "implementer") == [None]
    assert (Path(result["workspace"]) / ("nested/partial.py" if residual == "nested-repository" else "ignored.py")).exists()
    assert "implementer" not in agents.calls and "diff_reviewer" not in agents.calls
    assert scm.pushes == scm.creates == 0
    store.close()


def test_verified_primary_identity_survives_fallback_preflight_failure(tmp_path, monkeypatch, acp_log, no_backoff):
    cfg = config(tmp_path, "--usage-limit", "--partial-work")
    cfg.profiles["reviewer"] = AcpProfile(kind="acp", provider="codex", model="independent-model", command=fixture_command())
    cfg.projects["demo"].roles["review"] = RoleAssignment(profile="reviewer")
    cfg.projects["demo"].stages.append(Stage(name="review", role="review", prompt="{previous_output}"))
    auth_ready = False
    def preflight(name, *unused):
        if name == "fallback" and not auth_ready:
            raise StageBlocked("fallback login required", "ACPAuthRequired")
    monkeypatch.setattr("oh_factory.coordinator.check_profile", preflight)
    store = StateStore(cfg.state_db)
    rows = Coordinator(cfg, store).run_job("demo", "j", "task")
    assert rows[0].error_code == "UsageLimit"
    reconcile_manual(cfg, store)
    rows = Coordinator(cfg, store).run_job("demo", "j", "task")
    assert rows[0].error_code == "ACPAuthRequired"
    assert (rows[0].profile, rows[0].model) == ("primary", "primary-model")
    assert store.contributing_models("j", "implement") == ["primary-model"]
    assert not any(e.get("model") == "fallback-model" for e in acp_log())
    store.close()
    store = StateStore(cfg.state_db)
    auth_ready = True
    rows = Coordinator(cfg, store).run_job("demo", "j", "task")
    assert [r.status for r in rows] == ["completed", "completed"]
    assert store.contributing_models("j", "implement") == ["primary-model", "fallback-model"]
    store.close()


def test_feedback_auth_failure_is_terminal_on_actual_verifier_job(delivery, acp_log):
    cfg, store, scm, agents, _ = delivery
    published = publish(delivery)
    feedback = finding(delivery)
    scm.findings = [feedback]
    repair(delivery)
    cfg.profiles["diff_reviewer"] = AcpProfile(kind="acp", provider="codex", model="diff-review-model",
        command=fixture_command("--auth-required", "--delivery"))
    def factory(name, profile, env):
        return AcpExecutor(name, profile, env) if name == "diff_reviewer" else agents.factory(name, profile, env)
    result = Coordinator(cfg, store, factory, skip_preflight=True).submit("demo", 3, scm)
    assert result["error_code"] == "ACPAuthRequired"
    verifier_job = f"{published['job_id']}:feedback:{feedback.key}"
    assert store.stages(verifier_job)[0].status == "blocked"
    assert store.db.execute("SELECT status FROM runs WHERE job_id=?", (verifier_job,)).fetchone()[0] == "blocked"
    assert store.contributing_models(verifier_job, "diff_reviewer") == []
    assert store.stages(published["job_id"])[-1].status == "completed"
    assert not any(e.get("method") == "session/prompt" for e in acp_log())
    store.close()
    store = StateStore(cfg.state_db)
    cfg.profiles["diff_reviewer"].command = fixture_command("--delivery")
    result = Coordinator(cfg, store, factory, skip_preflight=True).submit("demo", 3, scm)
    assert result["status"] == "published", result
    assert len(result["repairs"]) == 1
    assert store.db.execute("SELECT status FROM runs WHERE job_id=?", (verifier_job,)).fetchone()[0] == "completed"
    assert store.contributing_models(verifier_job, "diff_reviewer") == ["diff-review-model"]
    assert scm.pushes == 2 and scm.creates == 1
    store.close()


def test_api_setup_failure_does_not_contribute_unknown_work(tmp_path, monkeypatch):
    calls = []
    def transport(**kw):
        calls.append(kw["model"])
        return response(kw["model"])
    cfg, store, coordinator = setup(tmp_path, monkeypatch, transport)
    cfg.profiles["third"].model = cfg.profiles["second"].model
    cfg.profiles["reviewer"] = ApiProfile(kind="api", model="openai/reviewer", api_key_env="FIRST_KEY")
    cfg.projects["demo"].roles["review"] = RoleAssignment(profile="reviewer")
    cfg.projects["demo"].stages.append(Stage(name="review", role="review", prompt="{previous_output}"))
    rows = coordinator.run_job("demo", "j", "task")
    assert rows[0].error_code == "FallbackConflict"
    assert store.contributing_models("j", "implement") == []
    assert not calls
    store.close()
    store = StateStore(cfg.state_db)
    reconcile_manual(cfg, store)
    cfg.profiles["third"].model = "openai/third"
    def factory(name, profile, env):
        return ApiExecutor(name, profile, ApiConversation, env)
    rows = Coordinator(cfg, store, factory, env=coordinator.env).run_job("demo", "j", "task")
    assert [r.status for r in rows] == ["completed", "completed"]
    assert store.contributing_models("j", "implement") == ["first"]
    assert store.contributing_models("j", "review") == ["reviewer"]
    store.close()


def test_api_cleanup_failure_keeps_verified_response_identity(tmp_path, monkeypatch):
    cfg, store, coordinator = setup(tmp_path, monkeypatch, lambda **kw: response(kw["model"]))
    def close(self):
        raise RuntimeError("cleanup failed after provider response")
    monkeypatch.setattr(ApiConversation, "close", close)
    row = coordinator.run_job("demo", "j", "task")[0]
    assert row.error_code == "RuntimeError"
    assert store.contributing_models("j", "implement") == ["first"]
    assert row.model == "first"
    store.close()
