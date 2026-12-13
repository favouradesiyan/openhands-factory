"""Discovery keeps its isolated executor and runtime proof during profile fallback."""

import json
import time

import pytest

from oh_factory.config import AcpProfile
from oh_factory.fallback import ProviderFailure
from test_autofix import autofix, discover_one  # noqa: F401
from test_delivery import delivery  # noqa: F401


def test_discovery_profile_fallback_uses_isolated_runtime_proof(autofix, monkeypatch):
    factory, sandbox, _, _, _ = autofix
    cfg = factory.c.config
    cfg.profiles["hunter"] = AcpProfile(
        kind="acp", provider="claude-code", auth="api_key", model="primary-hunter", fallback=["backup-hunter"],
        partial_work="reset")
    cfg.profiles["backup-hunter"] = AcpProfile(
        kind="acp", provider="codex", auth="api_key", model="backup-hunter-model")
    original = sandbox.executor
    attempts = []

    def isolated(self, name, profile, env):
        attempts.append(name)
        if name == "hunter":
            class Unavailable:
                def run_stage(self, *args, **kwargs):
                    error = ProviderFailure("fixture quota exhausted before a turn", "UsageLimit")
                    error.stage_metadata = {"contributed": False}
                    raise error
            return Unavailable()
        return original(self, "hunter" if name == "backup-hunter" else name, profile, env)

    monkeypatch.setattr(sandbox, "executor", isolated)
    finding = discover_one(autofix)
    assert finding["status"] == "verified"
    assert attempts == ["hunter", "backup-hunter", "verifier"]
    row = factory.store.db.execute("SELECT * FROM stages WHERE role='hunter'").fetchone()
    assert row["profile"] == "backup-hunter"
    assert row["model"] == "backup-hunter-model"
    assert json.loads(row["models"]) == ["backup-hunter-model"]
    assert factory.store.circuit("hunter")["reason"].startswith("UsageLimit")


@pytest.mark.parametrize("partial_work", ["reset", "preserve"])
@pytest.mark.parametrize("upstream_path", ["README", "calculator.py"])
def test_fresh_checkout_restart_recaptures_baseline_without_resetting_history(
        autofix, monkeypatch, partial_work, upstream_path):
    from oh_factory.scm import git
    from test_autofix_recovery import reopen, reviewed_auth_failure

    factory, _, scm, agents, base = autofix
    factory.c.config.profiles["implementer"] = AcpProfile(
        kind="acp", provider="codex", command=["true"],
        model="implementation-model", partial_work=partial_work)
    _, blocked = reviewed_auth_failure(autofix, monkeypatch)
    job = blocked["job_id"]
    before = {row.stage: row for row in factory.store.stages(job)}
    history = {stage: [dict(row) for row in factory.store.attempt_log(job, stage)] for stage in before}
    target = base / upstream_path
    target.write_text(target.read_text() + "\n# upstream addition\n")
    git(base, "commit", "-am", "test: advance recovery base")
    new_base = git(base, "rev-parse", "HEAD")
    factory = reopen(autofix)[0]
    assert factory.discover()["attempts"] == 1
    heads = []
    agents.hooks["implementer"] = lambda workspace: heads.append(git(workspace, "rev-parse", "HEAD"))
    result = factory.c.tick("demo")
    assert result["status"] == "published", (result.get("error_code"), result.get("error"))
    assert heads == [new_base] and result["base_sha"] == new_base
    assert scm.pushes == scm.creates == 1
    baseline = factory.store.db.execute(
        "SELECT sha FROM stage_baselines WHERE job_id=? AND stage='implementer'", (job,)).fetchone()
    assert (baseline["sha"] if baseline else None) == (new_base if partial_work == "reset" else None)
    factory = reopen((factory, *autofix[1:]))[0]
    for row in factory.store.stages(job):
        assert row.attempts == before[row.stage].attempts + 1
        assert set(json.loads(before[row.stage].models)) <= set(json.loads(row.models))
        assert [dict(a) for a in factory.store.attempt_log(job, row.stage)][:len(history[row.stage])] == history[row.stage]
    assert factory.store.delivery(job)["status"] == "published"


def test_owned_restart_keeps_unknown_contributors_and_attempts(autofix, monkeypatch):
    from test_autofix_recovery import reopen, reviewed_auth_failure

    factory, *_ = autofix
    factory.c.config.profiles["implementer"] = AcpProfile(
        kind="acp", provider="codex", command=["true"],
        model="implementation-model", partial_work="reset")
    _, blocked = reviewed_auth_failure(autofix, monkeypatch)
    job = blocked["job_id"]
    factory.store.stage_metadata(job, "implementer", {"model": None})
    before = {row.stage: row for row in factory.store.stages(job)}
    history = {stage: [dict(row) for row in factory.store.attempt_log(job, stage)] for stage in before}
    assert factory.store.db.execute("SELECT 1 FROM stage_baselines WHERE job_id=?", (job,)).fetchone()
    assert factory.store.claim(job, "restart-test", 60)
    factory.store.save_delivery(job, factory.store.delivery(job), restart_owner="restart-test")
    factory = reopen(autofix)[0]
    assert not factory.store.db.execute("SELECT 1 FROM stage_baselines WHERE job_id=?", (job,)).fetchone()
    assert None in factory.store.contributing_models(job, "implementer")
    for row in factory.store.stages(job):
        assert row.attempts == before[row.stage].attempts
        assert row.models == before[row.stage].models
        assert [dict(a) for a in factory.store.attempt_log(job, row.stage)] == history[row.stage]


def _spawn_quota(connection, host, key, name, profile, env, prompt, model, iterations, deadline):
    """Inject a typed original at the SDK boundary in a real spawned process."""
    import openhands.sdk
    import openhands.sdk.workspace
    from acp.exceptions import RequestError
    from oh_factory.discovery import _remote_turn

    class Conversation:
        id = "unavailable-primary"
        def __init__(self, **kwargs):
            self.agent = kwargs["agent"]
        def send_message(self, prompt):
            if host == "before":
                self.fail()
        def fail(self):
            raise RequestError(-32603, "PRIVATE", {"codexErrorInfo": "usageLimitExceeded"})
        def run(self):
            self.fail()
        def close(self):
            pass

    openhands.sdk.Conversation = Conversation
    openhands.sdk.workspace.RemoteWorkspace = lambda **kw: None
    _remote_turn(connection, host, key, name, profile, env, prompt, model, iterations, deadline)


@pytest.mark.parametrize("role,phase", [("hunter", "before"), ("verifier", "before"), ("verifier", "during")])
def test_spawned_quota_preserves_independence(autofix, monkeypatch, role, phase):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from oh_factory import discovery

    f, sandbox, *_ = autofix
    profiles = f.c.config.profiles
    profiles[role] = AcpProfile(kind="acp", provider="codex", model="primary", auth="api_key",
                                fallback=["backup"])
    profiles["backup"] = AcpProfile(kind="acp", provider="codex", model="independent", auth="api_key")
    f.c.agent_env["OPENAI_API_KEY"] = "fixture-only"
    built = []
    original = sandbox.executor

    @contextmanager
    def workspace(self):
        yield SimpleNamespace(host=phase, api_key="workspace-only")

    def executor(self, name, profile, env):
        built.append(name)
        if name == role:
            isolated = discovery.DiscoverySandbox(self.source, f.policy, time.time() + 60, env)
            return isolated.executor(name, profile, env)
        # The fixture supplies completed response evidence independently of the stock ACP transport.
        return original(self, role if name == "backup" else name, profile, env)

    monkeypatch.setattr(discovery, "_remote_turn", _spawn_quota)
    monkeypatch.setattr(discovery.DiscoverySandbox, "workspace", workspace)
    monkeypatch.setattr(sandbox, "executor", executor)
    f.discover()
    finding, = f.store.findings("demo")
    assert f.store.circuit(role)["reason"] == "UsageLimit"
    assert built == (["hunter", "backup", "verifier"] if role == "hunter" else ["hunter", "verifier", "backup"])
    row = f.store.db.execute("SELECT * FROM stages WHERE role=?", (role,)).fetchone()
    assert row["profile"] == "backup"
    if phase == "before":
        assert finding["status"] == "verified" and json.loads(row["models"]) == ["independent"]
    else:
        assert finding["error_code"] == "ModelConflict" and None in json.loads(row["models"])
    assert "PRIVATE" not in "\n".join(f.store.db.iterdump())
