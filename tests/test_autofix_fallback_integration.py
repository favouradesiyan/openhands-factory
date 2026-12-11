"""Discovery keeps its isolated executor and runtime proof during profile fallback."""

import json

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
