"""Persistence, restart and blocked-stage behaviour."""

import pytest

from oh_factory.config import load_config
from oh_factory.coordinator import Coordinator
from oh_factory.executors import StageResult
from oh_factory.errors import StageBlocked
from oh_factory.state import StateStore


class Scripted:
    """Executor double. ``script`` maps profile name -> list of behaviours."""

    def __init__(self, calls, script):
        self.calls, self.script = calls, script

    def factory(self, name, profile, env=None):
        outer = self

        class _Ex:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir=None):
                outer.calls.append(name)
                on_conversation(f"conv-{len(outer.calls)}")
                step = outer.script.get(name, ["ok"]).pop(0)
                if step == "interrupt":
                    raise KeyboardInterrupt  # simulates the coordinator dying mid-turn
                if isinstance(step, Exception):
                    raise step
                return StageResult(f"conv-{len(outer.calls)}", f"{name}-output", {"n": 1})

        return _Ex()


def _setup(mixed_config):
    cfg = load_config(mixed_config)
    return cfg, StateStore(cfg.state_db)


def test_restart_after_interrupted_turn_skips_completed_stages(mixed_config, fake_env):
    cfg, store = _setup(mixed_config)
    calls: list[str] = []
    script = Scripted(calls, {"claude": ["interrupt", "ok"]})

    with pytest.raises(KeyboardInterrupt):
        Coordinator(cfg, store, script.factory, env=fake_env).run_job("demo", "j", "t")
    assert [(r.stage, r.status) for r in store.stages("j")] == [
        ("implement", "completed"), ("review", "running"), ("verify", "pending")
    ]

    # New process: reopen the same database and run again.
    store2 = StateStore(cfg.state_db)
    rows = Coordinator(cfg, store2, script.factory, env=fake_env).run_job("demo", "j", "t")

    assert calls == ["codex", "claude", "claude", "internal"]  # codex not repeated
    assert [r.status for r in rows] == ["completed"] * 3
    assert rows[1].attempts == 2
    outcomes = [a["outcome"] for a in store2.attempt_log("j", "review")]
    assert outcomes == ["interrupted", "completed"]
    assert len({r.conversation_id for r in rows}) == 3


def test_rerun_of_finished_job_does_nothing(mixed_config, fake_env):
    cfg, store = _setup(mixed_config)
    calls: list[str] = []
    s = Scripted(calls, {})
    Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")
    Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")
    assert calls == ["codex", "claude", "internal"]


def test_blocked_stage_persists_error_and_stops(mixed_config, fake_env):
    cfg, store = _setup(mixed_config)
    calls: list[str] = []
    s = Scripted(calls, {"claude": [StageBlocked("sign in please", "ACPAuthRequired"), "ok"]})
    rows = Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")

    assert [r.status for r in rows] == ["completed", "blocked", "pending"]
    assert rows[1].error_code == "ACPAuthRequired" and "sign in" in rows[1].error
    assert "internal" not in calls

    rows = Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")
    assert [r.status for r in rows] == ["completed"] * 3
    assert rows[1].error is None  # cleared once the operator unblocks it


def test_preflight_blocks_missing_login_before_launching(mixed_config, tmp_path):
    cfg, store = _setup(mixed_config)
    calls: list[str] = []
    env = {"CODEX_HOME": str(tmp_path / "empty")}
    rows = Coordinator(cfg, store, Scripted(calls, {}).factory, env=env).run_job(
        "demo", "j", "t"
    )
    assert calls == []
    assert rows[0].status == "blocked" and rows[0].error_code == "ACPAuthRequired"
    assert "codex login" in rows[0].error


def test_unexpected_error_is_persisted_as_blocked(mixed_config, fake_env):
    cfg, store = _setup(mixed_config)
    s = Scripted([], {"codex": [RuntimeError("boom")]})
    rows = Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")
    assert rows[0].status == "blocked" and "boom" in rows[0].error


def test_unblocking_by_changing_the_role_profile_takes_effect(mixed_config, fake_env):
    cfg, store = _setup(mixed_config)
    s = Scripted([], {"claude": [StageBlocked("no login", "ACPAuthRequired")]})
    Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")
    assert store.stages("j")[1].status == "blocked"

    cfg.projects["demo"].roles["review"].profile = "internal"
    cfg.projects["demo"].roles["review"].model = "m2"
    calls: list[str] = []
    rows = Coordinator(cfg, store, Scripted(calls, {}).factory, env=fake_env).run_job(
        "demo", "j", "t"
    )
    assert calls == ["internal", "internal"]
    assert [(r.profile, r.status) for r in rows][1] == ("internal", "completed")
    assert rows[1].model == "m2"


def test_prompt_braces_and_changed_task(mixed_config, fake_env):
    from oh_factory.coordinator import render
    from oh_factory.errors import ConfigError

    assert render('json {"a": 1} for {task}', task="T") == 'json {"a": 1} for T'
    cfg, store = _setup(mixed_config)
    c = Coordinator(cfg, store, Scripted([], {}).factory, env=fake_env)
    c.run_job("demo", "j", "original")
    with pytest.raises(ConfigError, match="different task"):
        c.run_job("demo", "j", "something else")
