"""Persistence, restart and blocked-stage behaviour."""

import pytest

from conftest import reconcile_manual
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
                    error = KeyboardInterrupt()  # verified identity before an interrupted turn
                    error.stage_metadata = {"model": model or "fake-default"}
                    raise error
                if isinstance(step, Exception):
                    if getattr(step, "code", None) == "ACPAuthRequired":
                        step.stage_metadata = {"model": None, "contributed": False}
                    raise step
                return StageResult(f"conv-{len(outer.calls)}", f"{name}-output", {"n": 1}, {"model": model or "fake-default"})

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
    with pytest.raises(StageBlocked) as refusal:
        Coordinator(cfg, store2, script.factory, env=fake_env).run_job("demo", "j", "t")
    assert refusal.value.code == "WorkspaceDrainRequired"
    reconcile_manual(cfg, store2)
    rows = Coordinator(cfg, store2, script.factory, env=fake_env).run_job("demo", "j", "t")

    assert calls == ["codex", "claude", "claude", "internal"]  # codex not repeated
    assert [r.status for r in rows] == ["completed"] * 3
    assert rows[1].attempts == 2
    outcomes = [a["outcome"] for a in store2.attempt_log("j", "review")]
    assert outcomes == ["uncertain", "blocked", "reconciled", "completed"]
    assert len({r.conversation_id for r in rows}) == 3


def test_rerun_of_finished_job_does_nothing(mixed_config, fake_env):
    cfg, store = _setup(mixed_config)
    calls: list[str] = []
    s = Scripted(calls, {})
    Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")
    finished = tuple(store.db.execute("SELECT * FROM runs WHERE job_id='j'").fetchone())
    Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")
    assert calls == ["codex", "claude", "internal"]
    assert tuple(store.db.execute("SELECT * FROM runs WHERE job_id='j'").fetchone()) == finished


def test_restart_after_final_stage_repairs_run_completion(mixed_config, fake_env, monkeypatch):
    from oh_factory.dashboard import Dashboard, Notifications

    monkeypatch.setattr('oh_factory.dashboard.os.environ', {})
    cfg, store = _setup(mixed_config)
    calls = []
    script = Scripted(calls, {})

    def crash_before_finish(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(store, 'finish_run', crash_before_finish)
    with pytest.raises(KeyboardInterrupt):
        Coordinator(cfg, store, script.factory, env=fake_env).run_job('demo', 'j', 't')
    rows = store.stages('j')
    assert all(r.status == 'completed' for r in rows)
    attempts = list(store.db.execute('SELECT * FROM attempts'))
    events = list(store.db.execute('SELECT * FROM stage_events'))
    assert store.db.execute("SELECT status FROM runs WHERE job_id='j'").fetchone()[0] == 'running'
    store.close()

    dashboard = Dashboard(cfg, cfg.state_db, stale_after=60)
    notices = []
    notifications = Notifications(dashboard, notices.append)
    resumed = StateStore(cfg.state_db)
    try:
        result = Coordinator(cfg, resumed, script.factory, env=fake_env).run_job('demo', 'j', 't')
        assert result == rows
        assert calls == ['codex', 'claude', 'internal']
        assert list(resumed.db.execute('SELECT * FROM attempts')) == attempts
        assert list(resumed.db.execute('SELECT * FROM stage_events')) == events
        run = dict(resumed.db.execute("SELECT * FROM runs WHERE job_id='j'").fetchone())
        assert run['status'] == 'completed' and run['finished_at'] is not None
        notifications.poll()
        notifications.poll()
        assert notices == ['completed']
        monkeypatch.setattr('oh_factory.dashboard.time.time', lambda: run['finished_at'] + 120)
        assert dashboard.snapshot('j')[0]['status'] == 'completed'
    finally:
        resumed.close()


def test_blocked_stage_persists_error_and_stops(mixed_config, fake_env):
    cfg, store = _setup(mixed_config)
    calls: list[str] = []
    s = Scripted(calls, {"claude": [StageBlocked("sign in please", "ACPAuthRequired"), "ok"]})
    rows = Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")

    assert [r.status for r in rows] == ["completed", "blocked", "pending"]
    assert rows[1].error_code == "ACPAuthRequired" and "sign in" in rows[1].error
    assert "internal" not in calls
    assert store.contributing_models("j", "review") == []
    reconcile_manual(cfg, store)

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

    reconcile_manual(cfg, store)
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
    # Inserted values are never re-scanned for placeholders.
    assert render("{task} | {previous_output}", task="keep {previous_output}",
                  previous_output="OUT") == "keep {previous_output} | OUT"
    cfg, store = _setup(mixed_config)
    c = Coordinator(cfg, store, Scripted([], {}).factory, env=fake_env)
    c.run_job("demo", "j", "original")
    with pytest.raises(ConfigError, match="different task"):
        c.run_job("demo", "j", "something else")


def test_changed_stage_sequence_requires_a_new_job(mixed_config, fake_env):
    from oh_factory.errors import ConfigError

    cfg, store = _setup(mixed_config)
    c = Coordinator(cfg, store, Scripted([], {"claude": [StageBlocked("x")]}).factory, env=fake_env)
    c.run_job("demo", "j", "t")
    stages = cfg.projects["demo"].stages
    cfg.projects["demo"].stages = [stages[0], stages[0].model_copy(update={"name": "extra"}), *stages[1:]]
    with pytest.raises(ConfigError, match="new job id"):
        c.run_job("demo", "j", "t")


def test_reassigning_preserves_last_attempt_until_a_new_one_starts(mixed_config, fake_env):
    cfg, store = _setup(mixed_config)
    s = Scripted([], {"claude": [StageBlocked("no login")]})
    Coordinator(cfg, store, s.factory, env=fake_env).run_job("demo", "j", "t")
    assert store.stages("j")[1].conversation_id is not None

    reconcile_manual(cfg, store)
    cfg.projects["demo"].roles["review"].profile = "internal"
    # The API key is missing, so preflight blocks before any new conversation starts.
    env = {k: v for k, v in fake_env.items() if k != "INTERNAL_LLM_API_KEY"}
    rows = Coordinator(cfg, store, s.factory, env=env).run_job("demo", "j", "t")
    assert rows[1].profile == "claude" and rows[1].conversation_id is not None
    assert rows[1].configured_profile == "internal"
    assert "reassigned" in [a["outcome"] for a in store.attempt_log("j", "review")]
