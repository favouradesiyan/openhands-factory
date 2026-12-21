"""Explicit requirement adoption preserves history and rebuilds all approval evidence."""

import fcntl
import json
from dataclasses import replace
from pathlib import Path

import pytest

from test_delivery import delivery, submit
from test_initial_repair import initial
from oh_factory.coordinator import Coordinator
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked
from oh_factory.scm import git
from oh_factory.state import StateStore


def blocked(delivery, *, publication="dry-run"):
    cfg, store, scm, agents, coordinator = delivery
    cfg.projects["demo"].initial_max_repairs = 5
    cfg.projects["demo"].publication = publication
    agents.hooks["diff_reviewer"] = lambda w: scm.issues.update({
        3: replace(scm.issues[3], title="Add answer and explanation")})
    result = submit(delivery)
    assert result["error_code"] == "RequirementsChanged"
    agents.hooks.clear()
    factory = Delivery(coordinator, "demo", scm)
    plan = factory.retry(3)
    plan["reason"] = "Accept the clarified scope and review the existing work against it."
    return factory, result, plan


@pytest.mark.parametrize("publication", ["dry-run", "enabled"])
def test_retry_replans_retains_work_and_uses_fresh_checks_and_review(delivery, publication):
    cfg, store, scm, agents, coordinator = delivery
    factory, old, plan = blocked(delivery, publication=publication)
    before = store.requirements_checkpoint(old["job_id"])
    factory.retry(3)  # Inspection changes no saved state or role count.
    assert store.requirements_checkpoint(old["job_id"]) == before
    assert len(agents.calls) == 4
    old_attempts = [dict(r) for r in store.attempt_log(old["job_id"], "implementer")]
    agents.hooks["implementer"] = lambda w: (w / "explanation.txt").write_text("The answer is 42.\n")
    result = factory.retry(3, plan)
    assert result["status"] == ("published" if publication == "enabled" else "dry-run")
    assert result["issue_snapshot"] == plan["to_snapshot"] != old["issue_snapshot"]
    assert len(agents.calls) == 8
    assert all("Add answer and explanation" in prompt for _, prompt in agents.prompts[4:])
    assert result["checks"]["run_id"] != old["checks"]["run_id"]
    assert result["reviewed_sha"] == result["checks"]["sha"] != old["reviewed_sha"]
    git(Path(result["workspace"]), "merge-base", "--is-ancestor", old["reviewed_sha"], result["reviewed_sha"])
    receipt, = result["initial_repair"]["receipts"]
    assert receipt["kind"] == "requirements" and receipt["round"] == 1
    assert receipt["input"]["task"] == old["task"]
    assert receipt["checks"] == old["checks"]
    assert receipt["snapshots"]["diff_reviewer"]["evidence_id"].endswith(":1")
    assert result["initial_repair"]["limit"] == 5
    assert all(r.attempts == 2 for r in store.stages(old["job_id"]))
    assert store.contributing_models(old["job_id"], "implementer") == ["implementation-model"]
    assert [dict(r) for r in store.attempt_log(old["job_id"], "implementer")][:len(old_attempts)] == old_attempts
    assert scm.creates == scm.pushes == (1 if publication == "enabled" else 0)


@pytest.mark.parametrize("exception", [KeyboardInterrupt, RuntimeError])
def test_commit_acknowledgement_loss_never_erases_or_recharges_receipt(delivery, monkeypatch, exception):
    cfg, store, scm, agents, coordinator = delivery
    factory, old, plan = blocked(delivery)
    original = store.retry_requirements
    def lose_ack(*args, **kwargs):
        original(*args, **kwargs)
        raise exception("lost admission acknowledgement")
    monkeypatch.setattr(store, "retry_requirements", lose_ack)
    with pytest.raises(exception):
        factory.retry(3, plan)
    pending = store.delivery(old["job_id"])
    assert pending["status"] == "pending"
    assert pending["issue_snapshot"] == plan["to_snapshot"]
    assert len(pending["initial_repair"]["receipts"]) == 1
    assert not pending.get("checks") and not pending.get("reviewed_sha")
    assert all(r.status == "pending" and r.output is None and r.input_sha is None
               for r in store.stages(old["job_id"]))
    store.close()
    reopened = StateStore(cfg.state_db)
    factory = Delivery(Coordinator(cfg, reopened, agents.factory, skip_preflight=True), "demo", scm)
    checkpoint = reopened.requirements_checkpoint(old["job_id"])
    with pytest.raises(StageBlocked, match="enrolled"):
        factory.retry(3, plan)
    assert reopened.requirements_checkpoint(old["job_id"]) == checkpoint
    result = factory.submit(3)
    assert result["status"] == "dry-run" and len(agents.calls) == 8
    assert len(result["initial_repair"]["receipts"]) == 1
    reopened.close()


@pytest.mark.parametrize("change", ["issue", "config", "profile", "fallback", "manifest", "reason", "dirty", "head"])
def test_stale_or_invalid_manifest_never_changes_saved_block(delivery, change):
    cfg, store, scm, agents, _ = delivery
    factory, old, plan = blocked(delivery)
    if change == "issue":
        scm.issues[3] = replace(scm.issues[3], body="Another edit")
    elif change == "config":
        cfg.projects["demo"].check_timeout += 1
    elif change == "profile":
        cfg.profiles["planner"].base_url = "https://example.invalid"
    elif change == "fallback":
        cfg.profiles["planner"].fallback = ["implementer"]
    elif change == "manifest":
        plan["checkpoint"] = "wrong"
    elif change == "reason":
        plan["reason"] = ""
    elif change == "dirty":
        Path(old["workspace"], "mine.txt").write_text("Keep my work")
    else:
        git(Path(old["workspace"]), "commit", "--allow-empty", "-m", "Unowned")
    checkpoint = store.requirements_checkpoint(old["job_id"])
    with pytest.raises(StageBlocked):
        factory.retry(3, plan)
    assert store.requirements_checkpoint(old["job_id"]) == checkpoint
    assert len(agents.calls) == 4 and scm.pushes == scm.creates == 0
    if change == "dirty":
        assert Path(old["workspace"], "mine.txt").read_text() == "Keep my work"


@pytest.mark.parametrize("unsafe", ["budget", "running", "unknown", "timeout", "intent", "remote", "draft",
                                     "publication", "autofix", "feature", "legacy", "missing_snapshot"])
def test_retry_refuses_unsafe_sources_and_evidence(delivery, unsafe):
    cfg, store, scm, agents, _ = delivery
    factory, old, plan = blocked(delivery)
    data = store.delivery(old["job_id"])
    if unsafe == "budget":
        data["initial_repair"]["limit"] = 0
    elif unsafe == "running":
        store.db.execute("UPDATE stages SET status='running' WHERE stage='implementer'")
    elif unsafe == "unknown":
        store.db.execute("UPDATE stages SET models='[null]' WHERE stage='implementer'")
    elif unsafe == "timeout":
        data["checks"]["timed_out"] = True
    elif unsafe == "intent":
        data["initial_repair"]["commit_intent"]["tree"] = "wrong"
    elif unsafe == "remote":
        scm.remote = data["reviewed_sha"]
    elif unsafe == "draft":
        scm.draft = object()
    elif unsafe == "publication":
        data["publication_intent"] = {"sha": data["reviewed_sha"]}
    elif unsafe == "autofix":
        data["autofix_fingerprint"] = "unverified"
    elif unsafe == "feature":
        store.db.execute("INSERT INTO feature_members VALUES (?,?,?)", (data["issue_identity"], "feature", "task"))
    elif unsafe == "legacy":
        data.pop("initial_repair")
    else:
        data.pop("issue_snapshot")
    store.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), old["job_id"]))
    store.db.commit()
    checkpoint = store.requirements_checkpoint(old["job_id"])
    with pytest.raises(StageBlocked):
        factory.retry(3)  # Reject without reaching source-specific admission or starting roles.
    assert store.requirements_checkpoint(old["job_id"]) == checkpoint
    assert len(agents.calls) == 4 and scm.pushes == scm.creates == 0


@pytest.mark.parametrize("busy", ["lease", "lock"])
def test_retry_inspection_and_apply_respect_active_ownership(delivery, busy):
    cfg, store, scm, agents, _ = delivery
    factory, old, plan = blocked(delivery)
    lock = factory._checkout_lock(old["job_id"])
    try:
        if busy == "lease":
            assert store.claim(old["job_id"], "other", 60)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(StageBlocked):
            factory.retry(3)
        assert factory.retry(3, plan) is None
        assert store.delivery(old["job_id"])["error_code"] == "RequirementsChanged"
        assert len(agents.calls) == 4
    finally:
        lock.close()


@pytest.mark.parametrize("race", ["membership", "lease", "stage"])
def test_transaction_rechecks_association_owner_and_evidence(delivery, monkeypatch, race):
    cfg, store, scm, agents, _ = delivery
    factory, old, plan = blocked(delivery)
    original = store.retry_requirements
    def race_admission(*args, **kwargs):
        if race == "membership":
            store.db.execute("INSERT INTO feature_members VALUES (?,?,?)", (old["issue_identity"], "f", "t"))
        elif race == "lease":
            store.db.execute("UPDATE leases SET expires=0")
        else:
            store.db.execute("UPDATE stages SET attempts=attempts+1 WHERE stage='planner'")
        store.db.commit()
        return original(*args, **kwargs)
    monkeypatch.setattr(store, "retry_requirements", race_admission)
    with pytest.raises(StageBlocked):
        factory.retry(3, plan)
    saved = store.delivery(old["job_id"])
    assert saved["issue_snapshot"] == old["issue_snapshot"]
    assert saved["initial_repair"]["receipts"] == [] and saved["error_code"] == "RequirementsChanged"
    assert len(agents.calls) == 4


def test_gitlab_retry_keeps_canonical_destination(delivery):
    cfg, store, scm, agents, _ = delivery
    cfg.projects["demo"].scm = "gitlab"
    scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
    scm.repo_aliases = {cfg.projects["demo"].repo, scm.canonical_repo}
    factory, old, plan = blocked(delivery)
    assert plan["destination"] == scm.canonical_repo
    result = factory.retry(3, plan)
    assert result["status"] == "dry-run"
    assert result["destination"] == old["destination"]
    assert result["checkout_source"] == old["checkout_source"]


def test_repeated_edits_consume_existing_budget_without_reset(delivery):
    cfg, store, scm, agents, _ = delivery
    factory, old, plan = blocked(delivery)
    for count in range(1, 6):
        result = factory.retry(3, plan)
        assert result["status"] == "dry-run"
        assert len(result["initial_repair"]["receipts"]) == count
        assert result["initial_repair"]["limit"] == 5
        scm.issues[3] = replace(scm.issues[3], title=f"Revision {count + 1}")
        assert factory.submit(3)["error_code"] == "RequirementsChanged"
        if count < 5:
            plan = factory.retry(3)
            plan["reason"] = "Approve the next explicitly reviewed scope change"
    cfg.projects["demo"].initial_max_repairs = 5
    with pytest.raises(StageBlocked) as exc:
        factory.retry(3)
    assert exc.value.code == "InitialRepairBudgetExhausted"
    assert len(agents.calls) == 24


def test_issue_edit_during_inspection_is_rejected(delivery, monkeypatch):
    cfg, store, scm, agents, _ = delivery
    factory, old, plan = blocked(delivery)
    original = scm.find_draft
    def changed(branch):
        scm.issues[3] = replace(scm.issues[3], body="Changed while inspecting")
        return original(branch)
    monkeypatch.setattr(scm, "find_draft", changed)
    with pytest.raises(StageBlocked) as exc:
        factory.retry(3, plan)
    assert exc.value.code == "RequirementsRetryConflict"
    assert store.delivery(old["job_id"])["issue_snapshot"] == old["issue_snapshot"]
    assert len(agents.calls) == 4


def test_large_history_refuses_admission_without_charging(delivery):
    cfg, store, scm, agents, _ = delivery
    factory, old, _ = blocked(delivery)
    store.db.execute("UPDATE stages SET output=? WHERE stage='planner'", ("x" * 200_001,))
    store.db.commit()
    plan = factory.retry(3)
    plan["reason"] = "Approved changed scope"
    with pytest.raises(StageBlocked) as exc:
        factory.retry(3, plan)
    assert exc.value.code == "InitialRepairHistoryTooLarge"
    saved = store.delivery(old["job_id"])
    assert saved["issue_snapshot"] == old["issue_snapshot"]
    assert saved["initial_repair"]["receipts"] == []


def test_retry_cli_plan_apply_and_invalid_json(delivery, monkeypatch, tmp_path, capsys):
    from oh_factory.cli import main
    cfg, store, scm, agents, coordinator = delivery
    factory, old, plan = blocked(delivery)
    monkeypatch.setattr("oh_factory.cli.load_config", lambda _: cfg)
    monkeypatch.setattr("oh_factory.cli.Coordinator",
                        lambda config, state: Coordinator(config, state, agents.factory,
                                                          skip_preflight=True, scms={"demo": scm}))
    args = ["retry", "-c", "unused.toml", "--project", "demo", "--issue", "3"]
    assert main(args + ["--plan"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["reason"] == "" and manifest["job_id"] == old["job_id"]
    path = tmp_path / "retry.json"
    path.write_text("null")
    assert main(args + ["--manifest", str(path)]) == 2
    capsys.readouterr()
    manifest["reason"] = "Approve the revised issue"
    path.write_text(json.dumps(manifest))
    assert main(args + ["--manifest", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "dry-run"


def test_retired_reviewer_does_not_contaminate_fresh_independent_fallback(delivery):
    from oh_factory.config import ApiProfile
    cfg, store, scm, agents, coordinator = delivery
    cfg.profiles["fresh-reviewer"] = ApiProfile(kind="api", model="fresh-review-model")
    cfg.projects["demo"].roles["plan_reviewer"].fallback = ["fresh-reviewer"]
    factory, old, plan = blocked(delivery)
    original = agents.factory
    def changed_effective_model(name, profile, env):
        executor = original(name, profile, env)
        run = executor.run_stage
        def observed(*args, **kwargs):
            result = run(*args, **kwargs)
            if name == "planner":
                result.metadata["model"] = "plan-review-model"
            return result
        executor.run_stage = observed
        return executor
    coordinator.executor_factory = changed_effective_model
    result = factory.retry(3, plan)
    assert result["status"] == "dry-run", result
    assert "fresh-reviewer" in agents.calls
    assert store.contributing_models(old["job_id"], "planner") == ["plan-model", "plan-review-model"]
    assert store.contributing_models(old["job_id"], "plan_reviewer") == ["fresh-review-model"]
    retired = result["initial_repair"]["receipts"][0]["snapshots"]["plan_reviewer"]
    assert json.loads(retired["models"]) == ["plan-review-model"]


def test_prior_repair_findings_and_charges_survive_requirements_retry(initial):
    delivery, prompts, _ = initial
    cfg, store, scm, agents, coordinator = delivery
    def reject_once(workspace):
        agents.replies["plan_reviewer"] = ("Missing acceptance check\nVERDICT: REJECT"
            if agents.calls.count("plan_reviewer") == 1 else "VERDICT: APPROVE")
    agents.hooks["plan_reviewer"] = reject_once
    factory, old, plan = blocked(delivery)
    prior = old["initial_repair"]["receipts"]
    assert len(prior) == 1 and prior[0]["kind"] == "reject"
    result = factory.retry(3, plan)
    assert result["status"] == "dry-run"
    assert result["initial_repair"]["receipts"][:-1] == prior
    assert result["initial_repair"]["receipts"][-1]["round"] == 2
    review = next(r for r in store.stages(old["job_id"]) if r.stage == "plan_reviewer")
    assert prior[0]["key"] + ":0" in review.output
    assert "Missing acceptance check" in prompts[-4][1]
