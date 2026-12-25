"""Operator recovery of legacy false-success reviews never creates repair credit."""

import fcntl
import json
from dataclasses import replace
from pathlib import Path

import pytest

from test_delivery import delivery, submit
from test_initial_repair import initial, reopen
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked


ROUTING_ERROR = "Warning: Falling back from WebSockets to HTTPS transport. workspace routing discovery failed"


def blocked(initial, stage="plan_reviewer", output=ROUTING_ERROR):
    env = initial[0]
    env[3].replies[stage] = output
    result = submit(env)
    assert result["error_code"] == "InitialRepairBudgetExhausted"
    factory = Delivery(env[-1], "demo", env[2])
    plan = factory.reconcile_review(3, stage)
    plan.update(reason="Inspected retained transcript: provider failed before review, no findings or file changes.",
                no_findings=True,
                worker_drain={"confirmed": True, "stopped_by": "operator",
                              "evidence": "All fixture workers exited; exact conversation transcript retained."})
    return factory, result, plan


@pytest.mark.parametrize("stage", ["plan_reviewer", "diff_reviewer"])
def test_recovery_preserves_budget_artifact_and_evidence_across_restart(initial, stage):
    env = initial[0]
    cfg, store, scm, agents, _ = env
    factory, old, plan = blocked(initial, stage)
    before = store.requirements_checkpoint(old["job_id"])
    assert factory.reconcile_review(3, stage)["no_findings"] is False
    assert store.requirements_checkpoint(old["job_id"]) == before
    calls = list(agents.calls)
    rows = {r.stage: r for r in store.stages(old["job_id"])}
    history = [dict(r) for r in store.attempt_log(old["job_id"], stage)]
    pending = factory.reconcile_review(3, stage, plan)
    assert agents.calls == calls and scm.pushes == scm.creates == 0
    assert pending["initial_repair"] == old["initial_repair"]
    assert len(pending["initial_repair"]["receipts"]) == 5
    receipt, = pending["review_recoveries"]
    assert receipt["snapshot"]["output"] == ROUTING_ERROR
    assert receipt["snapshot"]["evidence_id"] == rows[stage].evidence_id
    assert receipt["snapshot"]["models"] == rows[stage].models
    assert receipt["snapshot"]["attempts"] == 6
    assert [dict(r) for r in store.attempt_log(old["job_id"], stage)][:len(history)] == history
    for row in store.stages(old["job_id"]):
        if row.stage != stage:
            assert row == rows[row.stage]
        else:
            assert row.status == "pending" and row.attempts == 6 and row.models == "[]"
            assert row.input_sha == rows[stage].input_sha
    with pytest.raises(StageBlocked):
        factory.reconcile_review(3, stage, plan)
    agents.replies[stage] = "VERDICT: APPROVE"
    resumed = reopen(initial)
    result = submit(resumed)
    assert result["status"] == "dry-run"
    assert len(result["initial_repair"]["receipts"]) == 5
    assert agents.calls.count("planner") == agents.calls.count("implementer") == 1
    assert agents.calls.count(stage) == 7
    assert result["review_recoveries"] == pending["review_recoveries"]
    resumed[1].close()


def test_new_rejection_after_recovery_has_no_extra_repair_credit(initial):
    factory, old, plan = blocked(initial)
    factory.reconcile_review(3, "plan_reviewer", plan)
    agents = initial[0][3]
    agents.replies["plan_reviewer"] = "The acceptance case still fails.\nVERDICT: REJECT"
    result = submit(initial[0])
    assert result["error_code"] == "InitialRepairBudgetExhausted"
    assert result["initial_repair"]["receipts"] == old["initial_repair"]["receipts"]
    assert agents.calls.count("planner") == 1


def test_fresh_review_still_requires_an_independent_model(initial):
    factory, old, plan = blocked(initial)
    factory.reconcile_review(3, "plan_reviewer", plan)
    coordinator = initial[0][-1]
    original = coordinator.executor_factory
    def same_author(name, profile, env):
        agent = original(name, profile, env)
        run = agent.run_stage
        def observed(*args, **kwargs):
            result = run(*args, **kwargs)
            return replace(result, metadata={"model": "plan-model"}) if name == "plan_reviewer" else result
        agent.run_stage = observed
        return agent
    coordinator.executor_factory = same_author
    initial[0][3].replies["plan_reviewer"] = "VERDICT: APPROVE"
    result = submit(initial[0])
    assert result["error_code"] == "ModelConflict"
    assert result["initial_repair"]["receipts"] == old["initial_repair"]["receipts"]
    assert "implementer" not in initial[0][3].calls


@pytest.mark.parametrize("output", ["VERDICT: REJECT", "VERDICT: APPROVE", "VERDICT: REJECT\nextra",
                                    "Quoted: `VERDICT: REJECT`", "verdict : reject", "REVIEW_PROGRESS: {}"])
def test_decisions_and_finding_reports_cannot_be_discarded(initial, output):
    factory, old, _ = blocked(initial)
    store = initial[0][1]
    store.db.execute("UPDATE stages SET output=? WHERE stage='plan_reviewer'", (output,))
    store.db.commit()
    checkpoint = store.requirements_checkpoint(old["job_id"])
    with pytest.raises(StageBlocked, match="without a decision"):
        factory.reconcile_review(3, "plan_reviewer")
    assert store.requirements_checkpoint(old["job_id"]) == checkpoint


@pytest.mark.parametrize("change", ["issue", "config", "profile", "fallback", "checkpoint", "dirty", "input",
                                     "reason", "drain", "no_findings", "extra", "consumed", "snapshot", "admitted"])
def test_stale_or_unattested_recovery_changes_nothing(initial, change):
    factory, old, plan = blocked(initial)
    cfg, store, scm, agents, _ = initial[0]
    if change == "issue":
        scm.issues[3] = replace(scm.issues[3], body="Changed requirements")
    elif change == "config":
        cfg.projects["demo"].check_timeout += 1
    elif change == "profile":
        cfg.profiles["planner"].base_url = "https://example.invalid"
    elif change == "fallback":
        cfg.profiles["planner"].fallback = ["implementer"]
    elif change == "dirty":
        Path(old["workspace"], "mine.txt").write_text("Do not delete")
    elif change == "input":
        store.db.execute("UPDATE stages SET input_sha='changed' WHERE stage='plan_reviewer'")
        store.db.commit()
    elif change in ("consumed", "snapshot", "admitted"):
        data = store.delivery(old["job_id"])
        if change == "consumed":
            data["initial_repair"]["receipts"][-1]["input"]["evidence_id"] = plan["evidence_id"]
        elif change == "snapshot":
            data["initial_repair"]["receipts"][-1]["snapshots"]["plan_reviewer"]["evidence_id"] = plan["evidence_id"]
        else:
            data["initial_repair"].setdefault("reviews", []).append({"evidence_id": plan["evidence_id"]})
        store.save_delivery(old["job_id"], data)
    elif change == "drain":
        plan["worker_drain"]["confirmed"] = False
    elif change == "no_findings":
        plan["no_findings"] = 1
    else:
        plan[change] = "" if change == "reason" else "modified"
    before = store.requirements_checkpoint(old["job_id"])
    calls = list(agents.calls)
    with pytest.raises(StageBlocked):
        factory.reconcile_review(3, "plan_reviewer", plan)
    assert store.requirements_checkpoint(old["job_id"]) == before
    assert agents.calls == calls and scm.pushes == scm.creates == 0


@pytest.mark.parametrize("unsafe", ["running", "unknown_author", "empty_author", "timeout", "intent", "remote", "draft",
                                     "publication", "autofix", "feature", "legacy", "implementation"])
def test_uncertain_work_and_other_source_types_are_not_recoverable(initial, unsafe):
    factory, old, plan = blocked(initial)
    _, store, scm, agents, _ = initial[0]
    data = store.delivery(old["job_id"])
    if unsafe == "running":
        store.db.execute("UPDATE stages SET status='running' WHERE stage='planner'")
    elif unsafe == "unknown_author":
        store.db.execute("UPDATE stages SET models='[null]' WHERE stage='planner'")
    elif unsafe == "empty_author":
        store.db.execute("UPDATE stages SET models='[]' WHERE stage='planner'")
    elif unsafe == "implementation":
        store.db.execute("UPDATE stages SET attempts=1,models='[]' WHERE stage='implementer'")
    elif unsafe == "timeout":
        data["checks"] = {"timed_out": True}
    elif unsafe == "intent":
        data["initial_repair"]["commit_intent"] = {"tree": "unsettled"}
    elif unsafe == "remote":
        scm.remote = "remote-head"
    elif unsafe == "draft":
        scm.draft = object()
    elif unsafe == "publication":
        data["publication_intent"] = {"sha": "commit"}
    elif unsafe == "autofix":
        data["autofix_fingerprint"] = "unverified"
    elif unsafe == "feature":
        store.db.execute("INSERT INTO feature_members VALUES (?,?,?)", (data["issue_identity"], "feature", "task"))
    else:
        data.pop("initial_repair")
    store.db.execute("UPDATE deliveries SET data=? WHERE job_id=?", (json.dumps(data), old["job_id"]))
    store.db.commit()
    before = store.requirements_checkpoint(old["job_id"])
    with pytest.raises(StageBlocked):
        factory.reconcile_review(3, "plan_reviewer")
    assert store.requirements_checkpoint(old["job_id"]) == before


@pytest.mark.parametrize("failure", [KeyboardInterrupt, RuntimeError])
def test_commit_ack_loss_keeps_recovery_and_duplicate_cannot_replay(initial, monkeypatch, failure):
    factory, old, plan = blocked(initial)
    store = initial[0][1]
    original = store.reconcile_review
    def lose_ack(*args):
        original(*args)
        raise failure("commit reply lost")
    monkeypatch.setattr(store, "reconcile_review", lose_ack)
    with pytest.raises(failure):
        factory.reconcile_review(3, "plan_reviewer", plan)
    pending = store.delivery(old["job_id"])
    assert pending["status"] == "pending" and len(pending["review_recoveries"]) == 1
    assert pending["initial_repair"] == old["initial_repair"]
    before = store.requirements_checkpoint(old["job_id"])
    with pytest.raises(StageBlocked):
        factory.reconcile_review(3, "plan_reviewer", plan)
    assert store.requirements_checkpoint(old["job_id"]) == before


@pytest.mark.parametrize("busy", ["lease", "lock"])
def test_recovery_obeys_existing_ownership(initial, busy):
    factory, old, plan = blocked(initial)
    store = initial[0][1]
    with factory._checkout_lock(old["job_id"]) as lock:
        if busy == "lock":
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            assert store.claim(old["job_id"], "other", 60)
        for manifest in (None, plan):
            with pytest.raises(StageBlocked):
                factory.reconcile_review(3, "plan_reviewer", manifest)
    store.release(old["job_id"], "other")


def test_recovery_fingerprint_must_be_restored_before_resume(initial):
    factory, old, plan = blocked(initial)
    factory.reconcile_review(3, "plan_reviewer", plan)
    agents = initial[0][3]
    calls = list(agents.calls)
    file = Path(old["workspace"], "mine.txt")
    file.write_text("local work")
    assert submit(initial[0])["error_code"] == "WorkspaceDrainRequired"
    assert agents.calls == calls and file.read_text() == "local work"
    file.unlink()
    agents.replies["plan_reviewer"] = "VERDICT: APPROVE"
    assert submit(initial[0])["status"] == "dry-run"


def test_discarded_unknown_reviewer_baseline_cannot_restore_identity(initial):
    factory, old, plan = blocked(initial)
    store = initial[0][1]
    store.db.execute("UPDATE stages SET models='[null]' WHERE stage='plan_reviewer'")
    store.db.commit()
    store.capture_baseline(old["job_id"], "plan_reviewer", old["base_sha"])
    plan.update(factory.reconcile_review(3, "plan_reviewer"))
    plan.update(reason="Inspected empty provider response and stopped workers", no_findings=True,
                worker_drain={"confirmed": True, "stopped_by": "operator", "evidence": "exited"})
    result = factory.reconcile_review(3, "plan_reviewer", plan)
    assert result["review_recoveries"][0]["snapshot"]["models"] == "[null]"
    assert result["review_recoveries"][0]["baseline"]["models"] == "[null]"
    assert not store.db.execute("SELECT * FROM stage_baselines WHERE stage='plan_reviewer'").fetchall()
    initial[0][3].replies["plan_reviewer"] = "VERDICT: APPROVE"
    assert submit(initial[0])["status"] == "dry-run"
    assert store.contributing_models(old["job_id"], "planner") == ["plan-model"]


@pytest.mark.parametrize("race", ["membership", "stage", "lease"])
def test_atomic_recovery_rechecks_ownership_and_checkpoint(initial, monkeypatch, race):
    factory, old, plan = blocked(initial)
    store = initial[0][1]
    original = store.reconcile_review
    saved = store.delivery(old["job_id"])
    def changed(job, owner, inspection, attestation):
        if race == "membership":
            store.db.execute("INSERT INTO feature_members VALUES (?,?,?)", (old["issue_identity"], "feature", "task"))
        elif race == "stage":
            store.db.execute("UPDATE stages SET output='changed' WHERE stage='plan_reviewer'")
        else:
            store.db.execute("UPDATE leases SET owner='replacement' WHERE job_id=?", (job,))
        store.db.commit()
        return original(job, owner, inspection, attestation)
    monkeypatch.setattr(store, "reconcile_review", changed)
    with pytest.raises(StageBlocked):
        factory.reconcile_review(3, "plan_reviewer", plan)
    data = store.delivery(old["job_id"])
    assert data == saved
    assert not data.get("review_recoveries")


def test_operator_attestation_is_required_even_for_nonprovider_malformed_text(initial):
    factory, old, _ = blocked(initial, output="No usable review was produced")
    store = initial[0][1]
    unconfirmed = factory.reconcile_review(3, "plan_reviewer")
    with pytest.raises(StageBlocked):
        factory.reconcile_review(3, "plan_reviewer", unconfirmed)
    assert not store.delivery(old["job_id"]).get("review_recoveries")


@pytest.mark.parametrize("stage", ["plan_reviewer", "diff_reviewer"])
def test_altered_rejection_cannot_be_retired(initial, monkeypatch, stage):
    """A partial restore can replace a saved rejection with text that contains no verdict."""
    env = initial[0]
    env[3].replies[stage] = "The acceptance case fails.\nVERDICT: REJECT"
    record = Delivery._record_initial_review
    with monkeypatch.context() as patch:
        def stop(self, job, number, data, lease, review):
            if review.stage == stage:
                raise StageBlocked("fixture stop before progress", "PublicationBlocked")
            return record(self, job, number, data, lease, review)
        patch.setattr(Delivery, "_record_initial_review", stop)
        job = submit(env)["job_id"]
    store, factory = env[1], Delivery(env[-1], "demo", env[2])
    with store.db:
        store.db.execute("UPDATE stages SET output=? WHERE stage=?", (ROUTING_ERROR, stage))
    before, calls = store.requirements_checkpoint(job), list(env[3].calls)
    with pytest.raises(StageBlocked, match="proof") as error:
        factory.reconcile_review(3, stage)
    assert error.value.code == "ReviewRecoveryUnavailable" and store.requirements_checkpoint(job) == before
    assert submit(env)["error_code"] == "PublicationBlocked"
    assert env[3].calls == calls and not store.delivery(job).get("review_recoveries")
    with pytest.raises(StageBlocked, match="proof"):
        factory.reconcile_review(3, stage)
    assert [r.output for r in store.stages(job) if r.stage == stage] == [ROUTING_ERROR]


@pytest.mark.parametrize("proof", ["digest", "input", "event", "approval", "approval-digest", "approval-models"])
def test_recovery_requires_completion_proof(initial, proof):
    """Both the plan and an already attested manifest refuse; the saved text is never proof of itself."""
    factory, old, plan = blocked(initial, "diff_reviewer")
    store, agents = initial[0][1], initial[0][3]
    attempts = "UPDATE attempts SET detail={} WHERE outcome='completed' AND stage="
    with store.db:
        store.db.execute({
            "digest": attempts.format("json_remove(detail,'$.output_sha256')") + "'diff_reviewer'",
            "input": attempts.format("json_set(detail,'$.input_sha','other')") + "'diff_reviewer'",
            "event": "DELETE FROM stage_events WHERE event='finished' AND stage='diff_reviewer'",
            "approval": "UPDATE stages SET output='Restored.\nVERDICT: APPROVE' WHERE stage='plan_reviewer'",
            "approval-digest": attempts.format("json_remove(detail,'$.output_sha256')") + "'plan_reviewer'",
            "approval-models": "UPDATE stage_events SET data=json_set(data,'$.models','[\"other\"]')"
                               " WHERE event='finished' AND stage='plan_reviewer'",
        }[proof])
    before, calls = store.requirements_checkpoint(old["job_id"]), list(agents.calls)
    for manifest in (None, plan):
        with pytest.raises(StageBlocked) as error:
            factory.reconcile_review(3, "diff_reviewer", manifest)
        assert error.value.code == ("ReviewRecoveryConflict" if proof.startswith("approval")
                                    else "ReviewRecoveryUnavailable")
    assert store.requirements_checkpoint(old["job_id"]) == before and agents.calls == calls


def test_cli_recovery_modes_and_invalid_manifest(mixed_config, monkeypatch, tmp_path, capsys):
    from oh_factory.cli import main
    calls = []
    def recover(self, issue, stage, manifest=None):
        calls.append((issue, stage, manifest))
        return {"status": "pending"} if manifest else {"no_findings": False}
    monkeypatch.setattr(Delivery, "__init__", lambda *a: None)
    monkeypatch.setattr(Delivery, "reconcile_review", recover)
    command = ["reconcile-review", "-c", str(mixed_config), "--project", "demo", "--issue", "3",
               "--stage", "plan_reviewer"]
    assert main(command + ["--plan"]) == 0
    file = tmp_path / "recovery.json"
    file.write_text('{"no_findings": true}')
    assert main(command + ["--manifest", str(file)]) == 0
    assert calls == [(3, "plan_reviewer", None), (3, "plan_reviewer", {"no_findings": True})]
    for value in ("null", "[]", "invalid"):
        file.write_text(value)
        assert main(command + ["--manifest", str(file)]) == 2
    assert len(calls) == 2
