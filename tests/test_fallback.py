"""Credential-free fallback acceptance using the real SDK and fake ACP transport."""
import json
from types import SimpleNamespace

import pytest
from acp.exceptions import RequestError

from conftest import fixture_command
from oh_factory.config import FactoryConfig
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.executors import AcpExecutor, StageResult
from oh_factory.fallback import ProviderFailure, acp_failure
from oh_factory.state import StateStore


def config(tmp_path, *flags):
    return FactoryConfig.model_validate({
        "state_db": str(tmp_path / "state.db"),
        "profiles": {
            "primary": {"kind": "acp", "provider": "codex", "model": "primary-model",
                        "command": fixture_command(*flags), "fallback": ["fallback"]},
            "fallback": {"kind": "acp", "provider": "codex", "model": "fallback-model",
                         "command": fixture_command()},
        },
        "projects": {"demo": {"workspace": str(tmp_path), "roles": {"implement": "primary"},
            "stages": [{"name": "implement", "role": "implement", "prompt": "{task}"}]}},
    })


@pytest.fixture
def no_backoff(monkeypatch):
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    return sleeps


@pytest.mark.parametrize("flag", ["--usage-limit", "--claude-usage-limit"])
def test_real_acp_limit_falls_back_and_restart_skips_circuit(tmp_path, acp_log, no_backoff, flag):
    cfg = config(tmp_path, flag, "--partial-work")
    store = StateStore(cfg.state_db)
    rows = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "first", "task")
    row = rows[0]
    assert row.status == "completed"
    assert (row.configured_profile, row.configured_model) == ("primary", "primary-model")
    assert (row.profile, row.model) == ("fallback", "fallback-model")
    assert "UsageLimit" in row.fallback_reason
    assert json.loads(row.models) == ["primary-model", "fallback-model"]
    assert (tmp_path / "partial.txt").read_text() == "retained partial work\n"
    assert store.circuit("primary")
    assert "fallback" in [a["outcome"] for a in store.attempt_log("first", "implement")]
    before = len([e for e in acp_log() if e.get("model") == "primary-model"])
    store.close()
    reopened = StateStore(cfg.state_db)
    again = Coordinator(cfg, reopened, skip_preflight=True).run_job("demo", "second", "task")
    assert again[0].status == "completed"
    assert again[0].attempts == 1
    assert len([e for e in acp_log() if e.get("model") == "primary-model"]) == before
    assert "fresh conversation" in [e["prompt"] for e in acp_log() if "prompt" in e][-1]


def test_sdk_transient_retries_precede_fallback_without_multiplying_budget(tmp_path, acp_log, no_backoff):
    cfg = config(tmp_path, "--transient")
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "completed" and row.profile == "fallback"
    models = [e["model"] for e in acp_log() if "model" in e]
    assert models == ["primary-model"] * 4 + ["fallback-model"]
    assert no_backoff == [5, 15, 30]
    assert row.attempts == 2  # SDK turn retries are not additional coordinator conversations.


def test_sdk_transient_recovers_on_primary(tmp_path, acp_log, no_backoff):
    cfg = config(tmp_path, "--transient-once")
    row = Coordinator(cfg, StateStore(cfg.state_db), skip_preflight=True).run_job("demo", "j", "t")[0]
    assert row.status == "completed" and row.profile == "primary"
    assert no_backoff == [5]


def test_unknown_error_is_not_a_fallback(tmp_path, acp_log):
    cfg = config(tmp_path, "--unknown-error")
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "t")[0]
    assert row.status == "blocked" and row.profile == "primary"
    assert not store.circuits()
    assert [e["model"] for e in acp_log() if "model" in e] == ["primary-model"]


def test_unsupported_override_never_runs_or_claims_requested_identity(tmp_path, acp_log):
    cfg = config(tmp_path, "--ignore-model")
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "t")[0]
    assert row.status == "blocked" and row.error_code == "ModelIdentityMissing"
    assert row.model is None and row.configured_model == "primary-model"
    assert not [e for e in acp_log() if e.get("method") == "session/prompt"]


@pytest.mark.parametrize("actual", [None, "author-model", "substituted-model"])
def test_effective_reviewer_model_is_checked_before_prompt(tmp_path, monkeypatch, actual):
    from conftest import StubConversation
    class Conversation(StubConversation):
        def __init__(self, **kw):
            super().__init__(agent=SimpleNamespace(current_model_id=actual))
        def run(self):
            pytest.fail("a mismatched reviewer must never be prompted")
    monkeypatch.setattr("oh_factory.executors.Conversation", Conversation)
    cfg = config(tmp_path)
    ex = AcpExecutor("primary", cfg.profiles["primary"], env={})
    ex.independent_models = {"author-model"}
    with pytest.raises(StageBlocked) as failure:
        ex.run_stage("review", tmp_path, "primary-model", lambda cid: None)
    assert failure.value.code == "ModelMismatch"
    assert failure.value.stage_metadata["model"] == actual


def test_independence_skips_conflicting_candidate(tmp_path, acp_log):
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    store.seed_job("j", "demo", "t", [{"stage": "implement", "role": "implement", "profile": "primary"}])
    row = Coordinator(cfg, store, skip_preflight=True).execute_stage(
        "demo", "j", "implement", "review", tmp_path,
        independent_from=["primary-model"], require_independent=True)
    assert row.profile == "fallback" and row.model == "fallback-model"
    assert [e["model"] for e in acp_log() if "model" in e] == ["fallback-model"]
    with pytest.raises(StageBlocked, match="candidate conflicts") as error:
        store.seed_job("k", "demo", "t", [{"stage": "implement", "role": "implement", "profile": "primary"}])
        Coordinator(cfg, store, skip_preflight=True).execute_stage(
            "demo", "k", "implement", "review", tmp_path,
            independent_from=["primary-model", "fallback-model"], require_independent=True)
    assert error.value.code == "ModelConflict"


@pytest.mark.parametrize("code", ["ReviewRejected", "CheckFailed", "PublicationBlocked", "RepairBudgetExhausted"])
def test_task_failure_never_falls_back(tmp_path, code):
    cfg = config(tmp_path)
    calls = []
    def factory(name, *unused):
        calls.append(name)
        class Executor:
            def run_stage(self, *args):
                raise StageBlocked("task outcome", code)
        return Executor()
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, factory, skip_preflight=True).run_job("demo", "j", "t")[0]
    assert row.error_code == code and calls == ["primary"] and not store.circuits()


def test_coordinator_backoff_then_fallback_and_reset_time(tmp_path, no_backoff):
    cfg = config(tmp_path)
    cfg.profiles["primary"].retry_backoff = 2
    calls = []
    def factory(name, *unused):
        class Executor:
            def run_stage(self, prompt, ws, model, on_conversation, persistence_dir):
                calls.append(name)
                on_conversation(str(len(calls)))
                if name == "primary":
                    error = ProviderFailure("429", "ProviderUnavailable", transient=True, retry_after=3,
                                            reset_at=4_000_000_000)
                    error.stage_metadata = {"model": model, "tokens": {"total_tokens": 11}, "cost": 0.1}
                    raise error
                return StageResult("ok", "ok", {}, {"model": model, "tokens": {"total_tokens": 22}, "cost": 0.2})
        return Executor()
    store = StateStore(cfg.state_db)
    assert Coordinator(cfg, store, factory, skip_preflight=True).run_job("demo", "j", "t")[0].status == "completed"
    assert calls == ["primary"] * 3 + ["fallback"]
    assert no_backoff == [3, 4]
    assert store.circuit("primary")["unavailable_until"] == 4_000_000_000

    events = [dict(r) for r in store.db.execute("SELECT * FROM stage_events ORDER BY at")]
    failures = [json.loads(r["data"]) for r in events if r["event"] in ("retry", "fallback")]
    assert len(failures) == 3
    assert all(json.loads(r["tokens"])["total_tokens"] == 11 and r["cost"] == 0.1 for r in failures)
    final = json.loads(events[-1]["data"])
    assert json.loads(final["tokens"])["total_tokens"] == 22 and final["cost"] == 0.2


@pytest.mark.parametrize("change", [
    {"fallback": ["unknown"]}, {"fallback": ["primary"]}, {"fallback": ["fallback", "fallback"]},
])
def test_invalid_chains_are_rejected(tmp_path, change):
    raw = config(tmp_path).model_dump()
    raw["profiles"]["primary"].update(change)
    with pytest.raises(ValueError):
        FactoryConfig.model_validate(raw)


def test_cycle_and_role_override_validation(tmp_path):
    raw = config(tmp_path).model_dump()
    raw["profiles"]["fallback"]["fallback"] = ["primary"]
    with pytest.raises(ValueError, match="cycle"):
        FactoryConfig.model_validate(raw)
    cfg = config(tmp_path)
    assert cfg.profile_chain("primary", []) == ["primary"]
    raw = cfg.model_dump()
    raw["projects"]["demo"]["roles"]["implement"]["fallback"] = ["missing"]
    with pytest.raises(ValueError, match="unknown fallback"):
        FactoryConfig.model_validate(raw)


def test_classifier_uses_structured_errors_not_arbitrary_output():
    assert acp_failure(RuntimeError("You've hit your limit"), "acp:x") is None
    assert acp_failure(RequestError(-32603, "unknown internal error"), "acp:x") is None
    error = acp_failure(RequestError(-32603, "Internal error", {"codexErrorInfo": "usageLimitExceeded"}), "acp:x")
    assert error.code == "UsageLimit"


def test_preserved_contributors_are_all_excluded_from_review(tmp_path, acp_log, no_backoff):
    cfg = config(tmp_path, "--usage-limit", "--partial-work")
    store = StateStore(cfg.state_db)
    coordinator = Coordinator(cfg, store, skip_preflight=True)
    assert coordinator.run_job("demo", "j", "t")[0].status == "completed"
    authors = store.contributing_models("j", "implement")
    store.seed_job("review", "demo", "t", [{"stage": "implement", "role": "implement", "profile": "primary"}])
    with pytest.raises(StageBlocked) as error:
        coordinator.execute_stage("demo", "review", "implement", "review", tmp_path,
                                  independent_from=authors, require_independent=True)
    assert error.value.code in ("ModelConflict", "ProfileUnavailable")


def test_opt_in_reset_removes_partial_work_and_old_contributors(tmp_path, acp_log, no_backoff):
    from test_delivery import git
    ws = tmp_path / "ws"
    ws.mkdir()
    git(ws, "init", "-b", "main")
    git(ws, "config", "user.email", "fixture@example.test")
    git(ws, "config", "user.name", "Fixture")
    (ws / "base.txt").write_text("baseline")
    git(ws, "add", ".")
    git(ws, "commit", "-m", "baseline")
    cfg = config(tmp_path, "--usage-limit", "--partial-work")
    cfg.profiles["primary"].partial_work = "reset"
    cfg.projects["demo"].workspace = str(ws)
    store = StateStore(cfg.state_db)
    row = Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "task")[0]
    assert row.status == "completed", row.error
    assert not (ws / "partial.txt").exists()
    assert (ws / "base.txt").read_text() == "baseline"
    assert json.loads(row.models) == ["fallback-model"]
    assert "reset to the clean stage baseline" in [e["prompt"] for e in acp_log() if "prompt" in e][-1]


def test_reset_requires_clean_baseline_and_preserves_existing_files(tmp_path):
    from test_delivery import git
    cfg = config(tmp_path)
    cfg.profiles["primary"].partial_work = "reset"
    git(tmp_path, "init", "-b", "main")
    (tmp_path / "unrelated.txt").write_text("do not delete")
    row = Coordinator(cfg, StateStore(cfg.state_db), skip_preflight=True).run_job("demo", "j", "t")[0]
    assert row.error_code == "DirtyWorkspace"
    assert (tmp_path / "unrelated.txt").read_text() == "do not delete"


def test_doctor_and_status_expose_fallback_chain_and_circuit(tmp_path, monkeypatch, capsys):
    from oh_factory.cli import main
    cfg = config(tmp_path)
    path = tmp_path / "factory.toml"
    path.write_text(f'''state_db = "{cfg.state_db}"
[profiles.primary]
kind = "acp"
provider = "codex"
fallback = ["fallback"]
[profiles.fallback]
kind = "api"
model = "fallback-model"
[projects.demo.roles]
implement = "primary"
review = "primary"
'''.replace('kind = "api"\nmodel', 'kind = "acp"\nprovider = "codex"\nmodel'))
    def preflight(name, profile):
        if name == "primary":
            raise StageBlocked("sign in with codex login", "ACPAuthRequired")
    monkeypatch.setattr("oh_factory.cli.check_profile", preflight)
    assert main(["doctor", "-c", str(path)]) == 0
    out = capsys.readouterr().out
    assert "primary -> fallback" in out and "ready    fallback" in out and "codex login" in out
    store = StateStore(cfg.state_db)
    store.seed_job("j", "demo", "t", [{"stage": "implement", "role": "implement", "profile": "primary", "model": "requested"}])
    store.start_attempt("j", "implement")
    store.fallback("j", "implement", "primary", "UsageLimit", 4_000_000_000)
    store.start_attempt("j", "implement", profile="fallback")
    store.stage_metadata("j", "implement", {"model": "actual"})
    assert main(["status", "-c", str(path), "--job-id", "j"]) == 0
    out = capsys.readouterr().out
    assert "profile=fallback" in out and "model=actual" in out and "requested=primary/requested" in out
    assert "UsageLimit" in out and "unavailable_until=" in out


def test_restart_immediately_after_limit_does_not_reenter_exhausted_profile(tmp_path, acp_log, no_backoff, monkeypatch):
    cfg = config(tmp_path, "--usage-limit")
    store = StateStore(cfg.state_db)
    original = store.fallback
    def persist_then_interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt
    monkeypatch.setattr(store, "fallback", persist_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        Coordinator(cfg, store, skip_preflight=True).run_job("demo", "j", "t")
    assert store.circuit("primary")
    previous = [e for e in acp_log() if e.get("model") == "primary-model"]
    reopened = StateStore(cfg.state_db)
    row = Coordinator(cfg, reopened, skip_preflight=True).run_job("demo", "j", "t")[0]
    assert row.status == "completed" and row.profile == "fallback"
    assert [e for e in acp_log() if e.get("model") == "primary-model"] == previous


def test_coordinator_retry_budget_and_wait_survive_restart(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    calls = []
    store = StateStore(cfg.state_db)
    def factory(name, profile, env):
        class Executor:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir):
                calls.append(name)
                on_conversation(str(len(calls)))
                if name == "primary":
                    error = ProviderFailure("fixture transient", "ProviderUnavailable", transient=True)
                    error.stage_metadata = {"model": model}
                    raise error
                return StageResult("fallback-conv", "ok", {}, {"model": model})
        return Executor()
    coordinator = Coordinator(cfg, store, factory, skip_preflight=True)
    monkeypatch.setattr(coordinator, "_wait", lambda *args: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        coordinator.run_job("demo", "j", "t")
    assert calls == ["primary"]
    waits = []
    reopened = StateStore(cfg.state_db)
    resumed = Coordinator(cfg, reopened, factory, skip_preflight=True)
    monkeypatch.setattr(resumed, "_wait", lambda delay, lease: waits.append(delay))
    assert resumed.run_job("demo", "j", "t")[0].status == "completed"
    assert calls == ["primary"] * 3 + ["fallback"]
    assert waits and 0 < waits[0] <= 1


def test_legacy_requested_model_is_not_migrated_as_verified_evidence(tmp_path):
    import sqlite3
    # Simulate the exact pre-#16 stage schema, leaving delivery receipts untouched.
    from oh_factory.state import SCHEMA
    db = sqlite3.connect(tmp_path / "old.db")
    db.executescript(SCHEMA)
    db.execute("ALTER TABLE stages ADD COLUMN input_sha TEXT")
    db.execute("INSERT INTO jobs VALUES ('j','demo','t',0)")
    db.execute("INSERT INTO stages (job_id,stage,seq,role,profile,model,status,updated_at)"
               " VALUES ('j','review',0,'review','requested-profile','requested-model','completed',0)")
    db.execute("INSERT INTO deliveries VALUES ('j', ?)", (json.dumps({"repair_limit": 2, "repairs": ["receipt"]}),))
    db.commit()
    db.close()
    store = StateStore(tmp_path / "old.db")
    assert store.stages("j")[0].model == "requested-model"  # opening is schema-only
    store.reconcile_model_identity("j")
    row = store.stages("j")[0]
    assert row.configured_model == "requested-model" and row.model is None
    assert store.contributing_models("j", "review") == [None]
    assert store.delivery("j") == {"repair_limit": 2, "repairs": ["receipt"]}


def test_second_store_during_first_attempt_does_not_add_unknown_author(tmp_path):
    raw = config(tmp_path).model_dump()
    raw["projects"]["demo"]["roles"]["review"] = "fallback"
    raw["projects"]["demo"]["stages"].append(
        {"name": "review", "role": "review", "prompt": "{previous_output}"})
    cfg = FactoryConfig.model_validate(raw)
    store = StateStore(cfg.state_db)
    calls = []
    observed_models = []

    def factory(name, *unused):
        class Executor:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir):
                calls.append(name)
                observer = StateStore(cfg.state_db)
                observed_models.append(observer.contributing_models("j", "implement"))
                observer.close()
                return StageResult("fresh", "ok", {}, {"model": model})
        return Executor()

    rows = Coordinator(cfg, store, factory, skip_preflight=True).run_job("demo", "j", "t")
    assert [r.status for r in rows] == ["completed", "completed"]
    assert calls == ["primary", "fallback"]
    assert observed_models == [[], ["primary-model"]]
    assert store.contributing_models("j", "implement") == ["primary-model"]
    store.close()


@pytest.mark.parametrize("already_upgraded", [False, True])
@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("committed", [False, True])
def test_legacy_partial_work_keeps_unknown_author(tmp_path, monkeypatch, already_upgraded, reset, committed):
    import sqlite3
    from oh_factory.scm import git
    from oh_factory.state import SCHEMA

    ws = tmp_path / "ws"
    ws.mkdir()
    git(ws, "init", "-b", "main")
    for key, value in {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test",
                       "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.test"}.items():
        monkeypatch.setenv(key, value)
    (ws / "base.txt").write_text("clean baseline")
    git(ws, "add", ".")
    git(ws, "commit", "-m", "baseline")
    baseline = git(ws, "rev-parse", "HEAD")
    (ws / "partial.txt").write_text("legacy author's partial work")
    if committed:
        git(ws, "add", ".")
        git(ws, "commit", "-m", "legacy partial work")
        baseline = git(ws, "rev-parse", "HEAD")

    raw = config(tmp_path).model_dump()
    raw["projects"]["demo"].update(workspace=str(ws), roles={"implement": "fallback", "review": "primary"},
        stages=[{"name": "implement", "role": "implement", "prompt": "{task}"},
                {"name": "review", "role": "review", "prompt": "{previous_output}"}])
    cfg = FactoryConfig.model_validate(raw)
    cfg.profiles["fallback"].partial_work = "reset" if reset else "preserve"
    # The historical schema has only a requested model, with no contributor ledger.
    db = sqlite3.connect(cfg.state_db)
    db.executescript(SCHEMA)
    db.execute("ALTER TABLE stages ADD COLUMN input_sha TEXT")
    db.execute("INSERT INTO jobs VALUES ('j','demo','t',0)")
    db.execute("INSERT INTO stages (job_id,stage,seq,role,profile,model,status,attempts,updated_at)"
               " VALUES ('j','implement',0,'implement','primary','primary-model','blocked',1,0)")
    db.execute("INSERT INTO stages (job_id,stage,seq,role,profile,model,status,updated_at)"
               " VALUES ('j','review',1,'review','primary','primary-model','pending',0)")
    # The parent runner did not record whether capture preceded the first attempt.
    db.execute("ALTER TABLE stage_baselines DROP COLUMN captured_attempt")
    db.execute("INSERT INTO stage_baselines (job_id,stage,sha) VALUES ('j','implement',?)", (baseline,))
    db.commit()
    db.close()
    store = StateStore(cfg.state_db)
    if already_upgraded:
        # A database opened by the previous migration already has the column, but lost this marker.
        with store.db:
            store.db.execute("UPDATE stages SET models=NULL WHERE stage='implement'")
        store.close()
        store = StateStore(cfg.state_db)
    assert store.contributing_models("j", "implement") == [None]
    assert store.stages("j")[1].models is None  # an unattempted stage has no unknown contribution
    calls = []

    def factory(name, *unused):
        class Executor:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir):
                calls.append(name)
                assert (workspace / "partial.txt").exists()
                return StageResult("resumed", "ok", {}, {"model": model})
        return Executor()

    rows = Coordinator(cfg, store, factory, skip_preflight=True).run_job("demo", "j", "t")
    if reset:
        assert rows[0].error_code == "ModelIdentityMissing"
        assert not calls
        assert store.contributing_models("j", "implement") == [None]
        assert (ws / "partial.txt").exists()
        assert git(ws, "rev-parse", "HEAD") == baseline
    else:
        assert rows[0].status == "completed"
        assert calls == ["fallback"]  # the possible original author never gets a review prompt
        assert store.contributing_models("j", "implement") == [None, "fallback-model"]
        assert rows[1].error_code == "ModelIdentityMissing"
    store.close()
    reopened = StateStore(cfg.state_db)
    assert reopened.contributing_models("j", "implement") == ([None] if reset else [None, "fallback-model"])
    reopened.close()


def test_expired_lease_cannot_checkpoint_acp_identity(tmp_path, monkeypatch, acp_log):
    from oh_factory.executors import VerifiedACPAgent
    from oh_factory.lease import Lease

    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    store.seed_job("j", "demo", "task", [
        {"stage": "implement", "role": "implement", "profile": "primary", "model": "primary-model"}])
    assert store.claim("j", "owner", 60)
    lease = Lease(store, "j", "owner", 60)
    original = VerifiedACPAgent.step

    def expire_before_step(agent, *args, **kwargs):
        with store.db:
            store.db.execute("UPDATE leases SET expires=0 WHERE job_id='j'")
        return original(agent, *args, **kwargs)

    monkeypatch.setattr(VerifiedACPAgent, "step", expire_before_step)
    with pytest.raises(StageBlocked) as failure:
        Coordinator(cfg, store, skip_preflight=True).execute_stage(
            "demo", "j", "implement", "task", tmp_path, lease=lease)
    assert failure.value.code == "LeaseLost"
    assert store.stages("j")[0].model is None
    assert store.contributing_models("j", "implement") == []
    assert not any(e.get("method") == "session/prompt" for e in acp_log())
    store.close()


@pytest.mark.parametrize("all_completed", [False, True])
def test_resume_revalidates_legacy_required_reviews(tmp_path, all_completed):
    import sqlite3
    from oh_factory.state import SCHEMA

    cfg = FactoryConfig.model_validate({
        "state_db": str(tmp_path / "legacy.db"),
        "profiles": {name: {"kind": "acp", "provider": "codex", "model": name}
                     for name in ("author", "reviewer")},
        "projects": {"demo": {"workspace": str(tmp_path),
            "roles": {"planner": "author", "plan_reviewer": "reviewer", "implementer": "author"},
            "stages": [{"name": role, "role": role, "prompt": "{task}"}
                       for role in ("planner", "plan_reviewer", "implementer")]}}})
    db = sqlite3.connect(cfg.state_db)
    db.executescript(SCHEMA)
    db.execute("INSERT INTO jobs VALUES ('j','demo','task',0)")
    for seq, role in enumerate(("planner", "plan_reviewer", "implementer")):
        profile = "reviewer" if role == "plan_reviewer" else "author"
        status = "pending" if role == "implementer" and not all_completed else "completed"
        db.execute("INSERT INTO stages (job_id,stage,seq,role,profile,model,status,output,updated_at)"
                   " VALUES (?,?,?,?,?,?,?,?,?)",
                   ("j", role, seq, role, profile, profile, status, "VERDICT: APPROVE", 0))
    db.commit()
    db.close()
    store = StateStore(cfg.state_db)

    def no_agent(*args):
        pytest.fail("Unverified cached reviews must block before new agent work")

    rows = Coordinator(cfg, store, no_agent, skip_preflight=True).run_job("demo", "j", "task")
    author = next(r for r in rows if r.stage == "planner")
    assert author.status == "blocked" and author.error_code == "ModelIdentityMissing"
    assert None in store.contributing_models("j", "plan_reviewer")
    assert store.db.execute("SELECT status FROM runs WHERE job_id='j'").fetchone()[0] == "blocked"
    store.close()


def test_pre_attempt_baseline_discards_unverified_interrupted_work(tmp_path, monkeypatch):
    from oh_factory.scm import git

    ws = tmp_path / "ws"
    ws.mkdir()
    git(ws, "init", "-b", "main")
    for key, value in {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test",
                       "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.test"}.items():
        monkeypatch.setenv(key, value)
    (ws / "base.txt").write_text("clean")
    git(ws, "add", ".")
    git(ws, "commit", "-m", "baseline")
    raw = config(tmp_path).model_dump()
    raw["projects"]["demo"].update(workspace=str(ws), roles={"implement": "fallback", "review": "primary"},
        stages=[{"name": "implement", "role": "implement", "prompt": "{task}"},
                {"name": "review", "role": "review", "prompt": "{previous_output}"}])
    cfg = FactoryConfig.model_validate(raw)
    cfg.profiles["fallback"].partial_work = "reset"
    calls = []

    def factory(name, *unused):
        class Executor:
            def run_stage(self, prompt, workspace, model, *unused):
                calls.append(name)
                if len(calls) == 1:
                    (workspace / "partial.txt").write_text("unverified author")
                    raise KeyboardInterrupt
                assert not (workspace / "partial.txt").exists()
                return StageResult("resumed", "ok", {}, {"model": model})
        return Executor()

    store = StateStore(cfg.state_db)
    with pytest.raises(KeyboardInterrupt):
        Coordinator(cfg, store, factory, skip_preflight=True).run_job("demo", "j", "t")
    assert store.db.execute("SELECT captured_attempt FROM stage_baselines").fetchone()[0] == 0
    store.close()
    store = StateStore(cfg.state_db)
    def auth_required(*unused):
        raise StageBlocked("sign in before a new turn", "ACPAuthRequired")
    monkeypatch.setattr("oh_factory.coordinator.check_profile", auth_required)
    blocked = Coordinator(cfg, store, factory).run_job("demo", "j", "t")
    assert blocked[0].error_code == "ACPAuthRequired"
    assert store.contributing_models("j", "implement") == []
    assert calls == ["fallback"]
    rows = Coordinator(cfg, store, factory, skip_preflight=True).run_job("demo", "j", "t")
    assert [r.status for r in rows] == ["completed", "completed"]
    assert calls == ["fallback", "fallback", "primary"]
    assert store.contributing_models("j", "implement") == ["fallback-model"]
    store.close()


def test_failed_reset_attempt_does_not_restore_discarded_unknown_author(tmp_path, monkeypatch):
    from oh_factory.scm import git

    ws = tmp_path / "ws"
    ws.mkdir()
    git(ws, "init", "-b", "main")
    for key, value in {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test",
                       "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.test"}.items():
        monkeypatch.setenv(key, value)
    (ws / "base.txt").write_text("clean")
    git(ws, "add", ".")
    git(ws, "commit", "-m", "baseline")
    cfg = config(tmp_path)
    cfg.projects["demo"].workspace = str(ws)
    cfg.profiles["primary"].partial_work = "reset"

    def factory(*unused):
        class Executor:
            def run_stage(self, prompt, workspace, *unused):
                (workspace / "partial.txt").write_text("unverified author")
                raise ProviderFailure("unavailable", "UsageLimit")
        return Executor()

    store = StateStore(cfg.state_db)
    rows = Coordinator(cfg, store, factory, skip_preflight=True).run_job("demo", "j", "t")
    assert rows[0].error_code == "UsageLimit"
    assert not (ws / "partial.txt").exists()
    assert store.contributing_models("j", "implement") == []
    store.close()


def test_classified_provider_error_does_not_echo_credential():
    error = acp_failure(RequestError(-32603, "Internal error", {
        "message": "You've hit your limit sk-synth-model-0001"}), "acp:x")
    assert error.code == "UsageLimit"
    assert "sk-synth-model-0001" not in str(error)
