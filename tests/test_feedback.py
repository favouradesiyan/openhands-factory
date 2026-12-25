"""Durable same-branch feedback coordination with local Git and fake SCM/executors."""

from conftest import reconcile_delivery
from dataclasses import replace
from pathlib import Path

import pytest

from oh_factory.coordinator import Coordinator
from oh_factory.feedback import Finding, FeedbackSnapshot
from oh_factory.errors import StageBlocked
from oh_factory.scm import git
from oh_factory.state import StateStore
from test_delivery import delivery, credential_delivery, submit, enable, new_head


def finding(delivery, source="pr-agent", **changes):
    scm = delivery[2]
    return replace(Finding(scm.draft.repo, scm.draft.number, scm.draft.sha, source, "signal-1",
        "Missing validation in answer.txt; add a regression check.", "qodo[bot]", 42, True), **changes)


def publish(delivery):
    enable(delivery)
    delivery[0].projects["demo"].feedback.review_bots = {"qodo[bot]": 42}
    result = submit(delivery)
    assert result["status"] == "published", result
    return result


def repair(delivery):
    # A real working-tree edit, independently checked and committed by Delivery.
    agents = delivery[3]
    agents.hooks["implementer"] = lambda ws: (ws / "validation.txt").write_text(
        str(agents.calls.count("implementer")))


def restart(delivery):
    cfg, store, scm, agents, _ = delivery
    store.close()
    store = StateStore(cfg.state_db)
    return cfg, store, scm, agents, Coordinator(cfg, store, agents.factory, skip_preflight=True)


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize("source", ["pr-agent", "github-check", "gitlab-job"])
def test_confirmed_feedback_repairs_same_branch_with_fresh_checks_and_review(delivery, provider, source):
    cfg, store, scm, agents, c = delivery
    cfg.projects["demo"].scm = provider
    scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
    scm.repo_aliases = {cfg.projects["demo"].repo, scm.canonical_repo}
    old = publish(delivery)
    scm.findings = [finding(delivery, source)]
    repair(delivery)
    result = c.tick("demo", scm)
    assert result["status"] == "published", result
    sha = result["reviewed_sha"]
    assert sha != old["reviewed_sha"]
    assert scm.creates == 1 and scm.updates == 1 and scm.pushes == 2
    assert scm.draft.number == old["draft_number"]
    assert scm.draft.branch == "factory/issue-3"
    assert git(Path(result["workspace"]), "rev-parse", "HEAD^") == old["reviewed_sha"]
    assert git(Path(result["workspace"]), "log", "-1", "--format=%s") == 'fix: implement demo:issue-3'
    assert agents.calls == ["planner", "plan_reviewer", "implementer", "diff_reviewer",
                            "diff_reviewer", "implementer", "diff_reviewer"]
    rows = store.stages(result["job_id"])
    assert rows[-1].input_sha == result["checks"]["sha"] == sha
    assert result["checks"]["status"] == "passed" and rows[-1].attempts == 2
    assert result["ci"] == {"sha": sha, "status": "pending"}
    assert len(result["repairs"]) == 1 and result["repairs"][0]["status"] == "published"
    receipt = next(iter(result["feedback_receipts"].values()))
    assert receipt["status"] == "repaired" and receipt["evidence_id"]
    assert len(store.attempt_log(result["job_id"], "diff_reviewer")) == 2
    assert result["repairs"][0]["review_model"] != result["repairs"][0]["model"]
    calls = list(agents.calls)
    c.tick("demo", scm)  # old feedback is now stale
    assert c.tick("demo", scm) is None
    assert agents.calls == calls and scm.pushes == 2


@pytest.mark.parametrize("changes", [
    {"sha": "obsolete"}, {"repo": "foreign/repo"}, {"draft_number": 999},
    {"actor": "lookalike[bot]"}, {"actor_id": 43}, {"bot": False},
    {"source": "comment"}, {"body": ""},
])
def test_stale_foreign_and_spoofed_findings_never_invalidate_head(delivery, changes):
    old = publish(delivery)
    scm, agents = delivery[2:4]
    scm.findings = [finding(delivery, **changes)]
    result = submit(delivery)
    assert result["status"] == "published" and result["reviewed_sha"] == old["reviewed_sha"]
    assert len(agents.calls) == 4 and scm.pushes == 1
    assert not result.get("repairs")
    assert delivery[1].stages(result["job_id"])[-1].input_sha == old["reviewed_sha"]


def test_verifier_rejects_noise_and_duplicate_receipt_does_not_run_again(delivery):
    old = publish(delivery)
    scm, agents = delivery[2:4]
    f = finding(delivery)
    scm.findings = [f, f]
    agents.replies["diff_reviewer"] = "No defect.\nVERDICT: REJECT"
    result = submit(delivery)
    assert result["feedback_receipts"][f.key]["status"] == "ignored"
    assert result["reviewed_sha"] == old["reviewed_sha"]
    assert len(agents.calls) == 5 and not result.get("repairs")
    delivery = restart(delivery)
    assert delivery[-1].tick("demo", scm) is None
    assert len(agents.calls) == 5 and scm.pushes == 1


@pytest.mark.parametrize("verdict", ["APPROVE", "VERDICT: APPROVE\ntrailing", "VERDICT: REJECT\nVERDICT: APPROVE"])
def test_malformed_verification_never_admits_repair(delivery, verdict):
    old = publish(delivery)
    delivery[2].findings = [finding(delivery)]
    delivery[3].replies["diff_reviewer"] = verdict
    result = submit(delivery)
    assert result["error_code"] == "ReviewRejected"
    assert not result.get("repairs") and delivery[2].pushes == 1
    assert result["reviewed_sha"] == old["reviewed_sha"]
    assert submit(delivery)["error_code"] == "ReviewRejected"


@pytest.mark.parametrize("model", [None, "implementation-model"])
def test_verifier_requires_an_independent_known_model(delivery, model):
    from oh_factory.config import AcpProfile
    publish(delivery)
    delivery[2].findings = [finding(delivery)]
    delivery[0].profiles["diff_reviewer"] = AcpProfile(kind="acp", provider="codex", model=model)
    assert submit(delivery)["error_code"] == "ModelConflict"
    assert len(delivery[3].calls) == 4 and delivery[2].pushes == 1


@pytest.mark.parametrize("mutation,code", [
    (lambda ws: (ws / "dirty").write_text("bad"), "DirtyWorkspace"),
    (new_head, "HeadMismatch"),
])
def test_verifier_may_not_edit_the_input(delivery, mutation, code):
    publish(delivery)
    delivery[2].findings = [finding(delivery)]
    delivery[3].hooks["diff_reviewer"] = mutation
    result = submit(delivery)
    assert result["error_code"] == code and not result.get("repairs")
    assert delivery[2].pushes == 1


def test_finding_retracted_during_verification_does_not_consume_budget(delivery):
    old = publish(delivery)
    scm, agents = delivery[2:4]
    f = finding(delivery)
    scm.findings = [f]
    agents.hooks["diff_reviewer"] = lambda ws: scm.findings.clear()
    result = submit(delivery)
    assert result["feedback_receipts"][f.key]["status"] == "obsolete"
    assert result["reviewed_sha"] == old["reviewed_sha"] and not result.get("repairs")
    assert scm.pushes == 1


def test_remote_move_during_verification_blocks_before_edit(delivery):
    publish(delivery)
    scm, agents = delivery[2:4]
    scm.findings = [finding(delivery)]
    def move(ws):
        scm.remote = "maintainer-head"
        scm.draft = replace(scm.draft, sha=scm.remote)
    agents.hooks["diff_reviewer"] = move
    assert submit(delivery)["error_code"] == "HeadMismatch"
    assert agents.calls.count("implementer") == 1 and scm.pushes == 1


@pytest.mark.parametrize("mode", ["no-change", "failed-check", "rejected-review", "same-model"])
def test_replacement_must_pass_new_checks_and_independent_review(delivery, mode):
    old = publish(delivery)
    cfg, store, scm, agents, c = delivery
    scm.findings = [finding(delivery)]
    repair(delivery)
    if mode == "no-change":
        agents.hooks.pop("implementer")
    elif mode == "failed-check":
        cfg.projects["demo"].checks = ["test ! -f validation.txt"]
    elif mode == "same-model":
        agents.hooks["implementer"] = lambda ws: (
            (ws / "validation.txt").write_text("fixed"),
            setattr(cfg.profiles["diff_reviewer"], "model", "implementation-model"))
    else:
        # Change the review reply in the implementer, after the verifier has returned.
        agents.hooks["implementer"] = lambda ws: (
            (ws / "validation.txt").write_text("fixed"),
            agents.replies.update(diff_reviewer="VERDICT: REJECT"))
    result = submit(delivery)
    assert result["status"] == "blocked", result
    assert result["error_code"] == {"no-change": "EmptyRepair", "failed-check": "CheckFailed",
        "rejected-review": "ReviewRejected", "same-model": "ModelConflict"}[mode]
    assert scm.pushes == 1 and scm.remote == old["reviewed_sha"]
    assert len(result["repairs"]) == 1


def test_budget_exhaustion_is_durable_and_cannot_be_raised_by_restart(delivery):
    delivery[0].projects["demo"].feedback.max_repairs = 1
    publish(delivery)
    scm, agents = delivery[2:4]
    scm.findings = [finding(delivery)]
    repair(delivery)
    assert submit(delivery)["status"] == "published"
    head = scm.remote
    scm.findings = [finding(delivery, id="second")]
    result = submit(delivery)
    assert result["error_code"] == "RepairBudgetExhausted"
    assert len(result["repairs"]) == result["repair_limit"] == 1
    assert any(r["status"] == "exhausted" for r in result["feedback_receipts"].values())
    calls = list(agents.calls)
    delivery = restart(delivery)
    delivery[0].projects["demo"].feedback.max_repairs = 99
    assert submit(delivery)["error_code"] == "RepairBudgetExhausted"
    assert delivery[-1].tick("demo", scm) is None
    assert agents.calls == calls and scm.remote == head and scm.pushes == 2


def test_published_dry_run_records_preview_without_turns_edits_or_receipts(delivery):
    old = publish(delivery)
    scm, agents = delivery[2:4]
    scm.findings = [finding(delivery)]
    delivery[0].projects["demo"].publication = "dry-run"
    repair(delivery)
    result = submit(delivery)
    assert result["feedback_preview"] and not result.get("feedback_receipts")
    assert len(agents.calls) == 4 and scm.remote == old["reviewed_sha"] and scm.pushes == 1
    enable(delivery)
    assert submit(delivery)["status"] == "published" and scm.pushes == 2


@pytest.mark.parametrize("boundary", ["verifier", "admission", "implementer", "reviewer", "push", "publish"])
def test_restart_reuses_receipts_budget_roles_and_publication_intent(delivery, monkeypatch, boundary):
    old = publish(delivery)
    cfg, store, scm, agents, c = delivery
    scm.findings = [finding(delivery), finding(delivery)]
    repair(delivery)
    def crash(*args, **kwargs):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        if boundary in ("verifier", "implementer", "reviewer"):
            role = "implementer" if boundary == "implementer" else "diff_reviewer"
            original = store.complete
            def complete(job, stage, output, evidence, **kwargs):
                result = original(job, stage, output, evidence, **kwargs)
                if stage == role and ((":feedback:" in job) == (boundary == "verifier")):
                    crash()
                return result
            m.setattr(store, "complete", complete)
        elif boundary == "admission":
            original = store.start_repair
            def admit(*args, **kwargs):
                original(*args, **kwargs)
                crash()
            m.setattr(store, "start_repair", admit)
        elif boundary == "push":
            original = scm.push
            def push(*args):
                original(*args)
                crash()
            m.setattr(scm, "push", push)
        else:
            scm.crash_after_create = True
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
    if boundary in ("push", "publish"):
        pending = store.delivery(old["job_id"])
        assert pending["publication_intent"] == {"expected": old["reviewed_sha"], "sha": scm.remote}
    delivery = restart(delivery)
    result = submit(delivery)
    assert result["status"] == "published", result
    assert len(result["repairs"]) == 1 and result["repairs"][0]["status"] == "published"
    assert agents.calls.count("planner") == agents.calls.count("plan_reviewer") == 1
    assert agents.calls.count("implementer") == 2 and agents.calls.count("diff_reviewer") == 3
    assert scm.pushes == 2 and scm.creates == 1
    assert result["checks"]["sha"] == scm.remote == result["reviewed_sha"] != old["reviewed_sha"]


def test_feedback_respects_lease_and_capacity(delivery):
    publish(delivery)
    cfg, store, scm, agents, c = delivery
    scm.findings = [finding(delivery)]
    repair(delivery)
    assert store.claim("demo:issue-3", "other", 60)
    assert c.tick("demo", scm) is None
    store.release("demo:issue-3", "other")
    assert store.claim("demo:other", "capacity", 60, project="demo", global_limit=4, project_limit=1)
    cfg.projects["demo"].max_active = 1
    assert c.tick("demo", scm) is None
    assert len(agents.calls) == 4
    store.release("demo:other", "capacity")
    assert c.tick("demo", scm)["status"] == "published" and scm.pushes == 2


def test_lost_lease_cannot_consume_feedback_or_publish(delivery):
    publish(delivery)
    cfg, store, scm, agents, c = delivery
    scm.findings = [finding(delivery)]
    def expire(ws):
        with store.db:
            store.db.execute("UPDATE leases SET expires=0 WHERE job_id='demo:issue-3'")
    agents.hooks["diff_reviewer"] = expire
    with pytest.raises(StageBlocked, match="lease ownership lost"):
        submit(delivery)
    assert not store.delivery("demo:issue-3").get("repairs") and scm.pushes == 1


def test_label_revocation_and_requirement_changes_block_repairs(delivery):
    publish(delivery)
    scm, agents = delivery[2:4]
    scm.findings = [finding(delivery)]
    agents.hooks["diff_reviewer"] = lambda ws: scm.issues.update({3: replace(scm.issues[3], body="Changed")})
    result = submit(delivery)
    assert result["error_code"] == "RequirementsChanged" and not result.get("repairs")
    assert scm.pushes == 1


def test_idle_published_issue_does_not_starve_next_issue(delivery):
    publish(delivery)
    scm = delivery[2]
    # First tick records exact-head CI state; subsequent idle polls must move on.
    submit(delivery)
    scm.issues[4] = replace(scm.issues[3], number=4, url="https://github.com/owner/repo/issues/4")
    # FakeSCM has one branch, so dry-run the second delivery.
    delivery[0].projects["demo"].publication = "dry-run"
    submit(delivery)
    result = delivery[-1].tick("demo", scm)
    assert result["job_id"] == "demo:issue-4" and result["status"] == "dry-run"


@pytest.mark.parametrize("invalid", [
    {"max_repairs": -1}, {"review_bots": {"bot": 0}}, {"review_bots": {"bot": True}},
    {"review_bots": {"bot": "42"}}, {"review_bots": {" ": 42}},
])
def test_feedback_config_rejects_invalid_limits_or_identities(invalid):
    from oh_factory.config import FeedbackPolicy
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        FeedbackPolicy.model_validate(invalid)


def test_ci_observation_tracks_only_current_head(delivery):
    old = publish(delivery)
    scm = delivery[2]
    scm.ci = "passed"
    result = submit(delivery)
    assert result["ci"] == {"sha": old["reviewed_sha"], "status": "passed"}
    scm.findings = [finding(delivery, "github-check")]
    repair(delivery)
    result = submit(delivery)
    assert result["ci"] == {"sha": scm.remote, "status": "pending"}
    assert scm.remote != old["reviewed_sha"]
    scm.findings = []
    scm.ci = "pending"
    assert submit(delivery)["ci"] == {"sha": scm.remote, "status": "pending"}


def test_wrong_snapshot_sha_cannot_invalidate_role_inputs(delivery, monkeypatch):
    old = publish(delivery)
    scm = delivery[2]
    monkeypatch.setattr(scm, "feedback", lambda *a: FeedbackSnapshot("old", (finding(delivery),), "passed"))
    result = submit(delivery)
    assert result["error_code"] == "HeadMismatch" and not result.get("feedback_receipts")
    assert delivery[1].stages(old["job_id"])[-1].input_sha == old["reviewed_sha"]
    assert scm.pushes == 1


def test_lease_expiry_during_snapshot_cannot_save_a_receipt(delivery, monkeypatch):
    old = publish(delivery)
    cfg, store, scm, agents, c = delivery
    def feedback(draft, bots):
        with store.db:
            store.db.execute("UPDATE leases SET expires=0 WHERE job_id='demo:issue-3'")
        return FeedbackSnapshot(draft.sha, (finding(delivery),), "failed")
    monkeypatch.setattr(scm, "feedback", feedback)
    with pytest.raises(StageBlocked, match="lease ownership lost"):
        submit(delivery)
    # The entry gate saved and cleared its marker while the lease was still held.
    kept = ("job_id", "updated_at")
    assert {k: v for k, v in store.delivery(old["job_id"]).items() if k not in kept} == {
        k: v for k, v in old.items() if k not in kept}
    assert len(agents.calls) == 4 and scm.pushes == 1


def test_interrupted_implementation_retries_with_one_repair_budget_entry(delivery):
    publish(delivery)
    cfg, store, scm, agents, c = delivery
    scm.findings = [finding(delivery)]
    def interrupt(ws):
        (ws / "partial.txt").write_text("partial repair")
        raise KeyboardInterrupt
    agents.hooks["implementer"] = interrupt
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    assert len(store.delivery("demo:issue-3")["repairs"]) == 1
    delivery = restart(delivery)
    reconcile_delivery(delivery)
    repair(delivery)
    result = submit(delivery)
    assert result["status"] == "published" and len(result["repairs"]) == 1
    assert "reconciled" in [r["outcome"] for r in delivery[1].attempt_log("demo:issue-3", "implementer")[:-1]]
    assert scm.pushes == 2


def test_new_head_after_crashed_repair_review_cannot_reuse_approval(delivery, monkeypatch):
    old = publish(delivery)
    cfg, store, scm, agents, c = delivery
    scm.findings = [finding(delivery)]
    repair(delivery)
    complete = store.complete
    def crash(job, stage, output, evidence, **kwargs):
        result = complete(job, stage, output, evidence, **kwargs)
        if job == old["job_id"] and stage == "diff_reviewer":
            raise KeyboardInterrupt
        return result
    with monkeypatch.context() as m:
        m.setattr(store, "complete", crash)
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
    data = store.delivery(old["job_id"])
    reviewed = store.stages(old["job_id"])[-1].input_sha
    new_head(Path(data["workspace"]))
    result = submit(restart(delivery))
    assert result["error_code"] == "HeadMismatch" and scm.pushes == 1
    assert reviewed != git(Path(data["workspace"]), "rev-parse", "HEAD")


def test_admission_receipt_and_role_invalidation_are_atomic(delivery, monkeypatch):
    import sqlite3
    publish(delivery)
    cfg, store, scm, agents, c = delivery
    job = "demo:issue-3"
    scm.findings = [finding(delivery)]
    proposals = []

    def propose(job_id, proposed, owner, **kwargs):
        proposals.append(proposed)
        raise StageBlocked("fixture stops before admission", "Refused")
    with monkeypatch.context() as patch:
        patch.setattr(store, "start_repair", propose)
        assert submit(delivery)["error_code"] == "Refused"
    data, = proposals
    saved = store.delivery(job)
    old_review = store.stages(job)[-1]
    assert store.claim(job, "worker", 60)
    with store.db:
        store.db.execute("CREATE TEMP TRIGGER fail_admission BEFORE UPDATE ON deliveries "
                         "BEGIN SELECT RAISE(ABORT, 'simulated crash'); END")
    with pytest.raises(sqlite3.IntegrityError, match="simulated crash"):
        store.start_repair(job, data, "worker", expected=saved)
    assert store.delivery(job) == saved
    assert store.stages(job)[-1] == old_review
    with store.db:
        store.db.execute("DROP TRIGGER fail_admission")
    store.start_repair(job, data, "worker", expected=saved)
    assert store.stages(job)[-1].status == "pending"
    reopened = StateStore(cfg.state_db)
    assert reopened.contributing_models(job, "diff_reviewer") == []
    assert reopened.contributing_models(job, "implementer") == ["implementation-model"]
    reopened.close()
    with pytest.raises(StageBlocked, match="already consumed"):
        store.start_repair(job, data, "worker", expected=saved)
    assert len(store.delivery(job)["repairs"]) == 1
    store.release(job, "worker")


@pytest.mark.parametrize("after_commit", [False, True])
def test_admission_error_cannot_persist_half_a_transition(delivery, monkeypatch, after_commit):
    publish(delivery)
    cfg, store, scm, agents, c = delivery
    scm.findings = [finding(delivery)]
    repair(delivery)
    admit = store.start_repair
    def fail(*args, **kwargs):
        if after_commit:
            admit(*args, **kwargs)
        raise RuntimeError("admission interrupted")
    with monkeypatch.context() as m:
        m.setattr(store, "start_repair", fail)
        result = submit(delivery)
        assert result["status"] == "blocked"
    row = store.stages("demo:issue-3")[-1]
    if after_commit:
        assert len(result["repairs"]) == 1 and "checks" not in result
        assert row.status == "pending" and row.input_sha is None
    else:
        assert not result.get("repairs") and result["checks"]["status"] == "passed"
        assert row.status == "completed" and row.input_sha == result["reviewed_sha"]
        assert result["feedback_receipts"][result["feedback_pending"]]["evidence_id"]
    calls = list(agents.calls)
    result = submit(restart(delivery))
    assert result["status"] == "published" and len(result["repairs"]) == 1
    assert scm.pushes == 2
    assert agents.calls == calls + ["implementer", "diff_reviewer"], "the verifier ran again"


@pytest.mark.parametrize("old_status,receipt_matches,after_binding,proof_matches", [
    ("pending", True, False, True), ("pending", False, False, True),
    ("running", True, False, True), ("pending", True, True, True),
    ("pending", True, True, False), ("pending", True, False, False),
])
def test_parent_admitted_repair_restarts_with_discarded_review_only(
    delivery, monkeypatch, old_status, receipt_matches, after_binding, proof_matches,
):
    publish(delivery)
    cfg, store, scm, agents, _ = delivery
    job = "demo:issue-3"
    scm.findings = [finding(delivery)]
    repair(delivery)
    admit = store.start_repair
    bind = store.bind_input
    def parent_admission(*args, **kwargs):
        admit(*args, **kwargs)
        # Exact persisted difference in 56dfeb5: discarded review ledger was SQL NULL.
        with store.db:
            store.db.execute("UPDATE stages SET models=NULL,status=? WHERE job_id=?"
                             " AND stage='diff_reviewer'", (old_status, job))
        if not after_binding:
            raise RuntimeError("parent runner stopped after admission")
    def parent_binding(bound_job, stage, sha, **kwargs):
        bind(bound_job, stage, sha, **kwargs)
        if after_binding and bound_job == job and stage == "diff_reviewer":
            raise RuntimeError("parent runner stopped after binding replacement SHA")
    with monkeypatch.context() as m:
        m.setattr(store, "start_repair", parent_admission)
        m.setattr(store, "bind_input", parent_binding)
        result = submit(delivery)
    assert result["status"] == "blocked" and len(result["repairs"]) == 1
    with store.db:
        store.db.execute("UPDATE stages SET identity_version=0 WHERE job_id=? AND stage='diff_reviewer'", (job,))
    if not receipt_matches:
        result["repair"]["receipt"] = "not-the-admitted-receipt"
    if not proof_matches:
        if after_binding:
            result["checks"]["sha"] = "not-the-checked-replacement"
        else:
            result["repair"]["prior_review_evidence"] = "not-the-discarded-review"
    if not receipt_matches or not proof_matches:
        store.save_delivery(job, result)
    resumed = restart(delivery)
    resumed[1].reconcile_model_identity(job)
    contributors = resumed[1].contributing_models(job, "diff_reviewer")
    assert resumed[1].contributing_models(job, "implementer") == ["implementation-model"]
    if old_status != "pending" or not receipt_matches or not proof_matches:
        assert contributors == [None]
    else:
        assert contributors == []
        result = submit(resumed)
        assert result["status"] == "published" and len(result["repairs"]) == 1
        assert scm.pushes == 2 and scm.creates == 1


def test_zero_budget_records_the_confirmed_blocker_without_editing(delivery):
    delivery[0].projects["demo"].feedback.max_repairs = 0
    old = publish(delivery)
    delivery[2].findings = [finding(delivery)]
    repair(delivery)
    result = submit(delivery)
    assert result["error_code"] == "RepairBudgetExhausted"
    assert result["repair_limit"] == 0 and not result.get("repairs")
    assert result["reviewed_sha"] == old["reviewed_sha"] and delivery[2].pushes == 1
    assert delivery[3].calls.count("implementer") == 1


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_repair_publication_preparation_recovers_without_rebuilding(delivery, monkeypatch, provider):
    cfg, store, scm, agents, c = delivery
    cfg.projects["demo"].scm = provider
    scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
    scm.repo_aliases = {cfg.projects["demo"].repo, scm.canonical_repo}
    initial = publish(delivery)
    scm.findings = [finding(delivery)]
    repair(delivery)
    original = scm.publish
    first = [True]
    def publish_then_wait(*args, **kwargs):
        draft = original(*args, **kwargs)
        if first[0]:
            first[0] = False
            raise StageBlocked("MR head is being prepared", "MRNotReady")
        return draft
    monkeypatch.setattr(scm, "publish", publish_then_wait)
    waiting = c.tick("demo", scm)
    assert waiting["status"] == waiting["repairs"][-1]["status"] == "waiting"
    assert waiting["reviewed_sha"] != initial["reviewed_sha"]
    assert waiting["reviewed_sha"] == waiting["checks"]["sha"] == scm.draft.sha
    calls = list(agents.calls)
    delivery = restart(delivery)
    resumed = delivery[-1].tick("demo", scm)
    assert resumed["status"] == resumed["repairs"][-1]["status"] == "published"
    assert resumed["reviewed_sha"] == waiting["reviewed_sha"]
    assert "repair" not in resumed and len(resumed["repairs"]) == 1
    assert next(iter(resumed["feedback_receipts"].values()))["status"] == "repaired"
    assert agents.calls == calls and scm.pushes == 2 and scm.creates == 1


def test_repair_preserves_prior_authors_in_independence_checks(delivery):
    old = publish(delivery)
    cfg, store, scm, agents, coordinator = delivery
    scm.findings = [finding(delivery)]
    repair(delivery)
    cfg.profiles["implementer"].model = "new-repair-author"
    original_hook = agents.hooks["implementer"]
    def edit_then_change_reviewer(ws):
        original_hook(ws)
        cfg.profiles["diff_reviewer"].model = "implementation-model"
    agents.hooks["implementer"] = edit_then_change_reviewer
    result = submit(delivery)
    assert result["error_code"] == "ModelConflict"
    assert store.contributing_models(result["job_id"], "implementer") == ["implementation-model", "new-repair-author"]
    assert scm.remote == old["reviewed_sha"] and len(result["repairs"]) == 1


def test_saved_unverified_model_cannot_pass_publication_or_feedback_gate(delivery):
    publish(delivery)
    cfg, store, scm, agents, coordinator = delivery
    with store.db:
        store.db.execute("UPDATE stages SET models=NULL, model=NULL WHERE stage='diff_reviewer'")
    result = submit(delivery)
    assert result["error_code"] == "PublicationBlocked"  # Refused before cached stage execution.
    assert not result.get("repairs") and scm.pushes == 1 and scm.updates == 0


def test_timestamp_only_published_poll_reaches_next_issue_after_restart(delivery, monkeypatch):
    from oh_factory.delivery import Delivery
    from oh_factory.scm import Issue
    old = publish(delivery)
    submit(delivery)  # Save the first CI snapshot before testing a no-change poll.
    cfg, store, scm, agents, coordinator = restart(delivery)
    scm.issues[4] = Issue(4, 'Next issue', 'Independent work',
                          'https://github.com/owner/repo/issues/4', ('factory:ready',))
    reached = []
    def checkout(workspace, base, branch):
        reached.append(branch)
        raise StageBlocked('Reached the next eligible issue', 'FixtureReached')
    monkeypatch.setattr(scm, 'checkout', checkout)
    result = coordinator.tick('demo', scm)
    assert result['job_id'] == 'demo:issue-4' and result['error_code'] == 'FixtureReached'
    assert reached == ['factory/issue-4']
    saved = store.delivery(old['job_id'])
    assert saved['status'] == 'published' and saved['reviewed_sha'] == old['reviewed_sha']
    assert not saved.get('repairs') and scm.pushes == 1
    assert Delivery(coordinator, 'demo', scm).tick() is None
    store.close()


@pytest.mark.parametrize('resolution', ['ignored', 'obsolete-before', 'obsolete-after'])
def test_successful_feedback_retry_clears_error_across_delivery_run_and_dashboard(delivery, monkeypatch, resolution):
    from oh_factory.dashboard import Dashboard
    monkeypatch.setattr('oh_factory.dashboard.os.environ', {})
    old = publish(delivery)
    cfg, store, scm, agents, coordinator = delivery
    event = finding(delivery)
    scm.findings = [event]
    def unavailable(workspace):
        raise StageBlocked('Temporary verifier outage', 'TransientVerifierError')
    agents.hooks['diff_reviewer'] = unavailable
    failed = submit(delivery)
    assert failed['error_code'] == 'TransientVerifierError'
    assert store.delivery(old['job_id'])['error_code'] == 'TransientVerifierError'
    # The failed verifier entered its turn, so its exit needs an attested drain first.
    reconcile_delivery(delivery)
    agents.hooks.pop('diff_reviewer')
    agents.replies['diff_reviewer'] = 'No actionable defect.\nVERDICT: REJECT'
    if resolution == 'obsolete-before':
        scm.findings.clear()
    elif resolution == 'obsolete-after':
        agents.hooks['diff_reviewer'] = lambda workspace: scm.findings.clear()
    cfg, store, scm, agents, coordinator = restart(delivery)
    result = coordinator.submit('demo', 3, scm)
    assert result['status'] == 'published' and result['error'] is result['error_code'] is None
    expected = 'ignored' if resolution == 'ignored' else 'obsolete'
    assert result['feedback_receipts'][event.key]['status'] == expected
    run = store.db.execute('SELECT status,error,error_code FROM runs WHERE job_id=?',
                           (old['job_id'],)).fetchone()
    assert tuple(run) == ('published', None, None)
    shown = Dashboard(cfg, cfg.state_db).snapshot(old['job_id'])[0]
    assert shown['status'] == 'published' and shown['error'] is shown['error_code'] is None
    assert not result.get('repairs') and scm.pushes == 1
    store.close()


def interrupted_repair(delivery, monkeypatch):
    publish(delivery)
    cfg, store, scm, agents, c = delivery
    scm.findings = [finding(delivery)]
    repair(delivery)
    original = store.start_repair
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("interrupted after durable repair reservation")
    with monkeypatch.context() as m:
        m.setattr(store, "start_repair", interrupted)
        blocked = submit(delivery)
    assert blocked["error_code"] == "RuntimeError" and len(blocked["repairs"]) == 1
    return restart(delivery), blocked


def test_tick_resumes_committed_repair_once_without_new_reservation(delivery, monkeypatch):
    delivery, blocked = interrupted_repair(delivery, monkeypatch)
    cfg, store, scm, agents, c = delivery
    calls = []
    from oh_factory.delivery import Delivery
    original = Delivery.submit
    def observe(self, *args, **kwargs):
        calls.append(args)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Delivery, "submit", observe)
    monkeypatch.setattr(store, "start_repair", lambda *args, **kwargs: pytest.fail("receipt must not be consumed twice"))
    result = c.tick("demo", scm)
    assert result["status"] == "published" and len(result["repairs"]) == 1
    assert result["repairs"][0]["receipt"] == blocked["repair"]["receipt"]
    assert result["repairs"][0]["attempt"] == blocked["repair"]["attempt"]
    assert result["feedback_receipts"][blocked["repair"]["receipt"]]["status"] == "repaired"
    assert scm.pushes == 2 and scm.creates == scm.updates == 1
    assert result["checks"]["sha"] == result["reviewed_sha"] == scm.draft.sha
    assert store.stages(result["job_id"])[-1].input_sha == scm.draft.sha
    assert len(calls) == 1
    agents_before = list(agents.calls)
    assert c.tick("demo", scm) is None
    assert agents.calls == agents_before and len(calls) == 1
    assert scm.pushes == 2


@pytest.mark.parametrize("reason", ["HeadMismatch", "ValueError", "KeyError", "AssertionError", "counter", "malformed"])
def test_tick_does_not_retry_nonresumable_or_malformed_repairs(delivery, monkeypatch, reason):
    delivery, blocked = interrupted_repair(delivery, monkeypatch)
    cfg, store, scm, agents, c = delivery
    data = store.delivery(blocked["job_id"])
    if reason == "counter":
        data["repairs"][-1]["resume_attempts"] = 3
    elif reason == "malformed":
        data["feedback_receipts"] = []
    else:
        data["error_code"] = reason
    store.save_delivery(blocked["job_id"], data)
    before = list(agents.calls)
    from oh_factory.delivery import Delivery
    monkeypatch.setattr(Delivery, "submit", lambda *args, **kwargs: pytest.fail("nonresumable repair must be skipped"))
    assert c.tick("demo", scm) is None
    assert agents.calls == before and scm.pushes == 1 and len(store.delivery(blocked["job_id"])["repairs"]) == 1


def test_tick_releases_reserved_slot_when_resume_save_fails(delivery, monkeypatch):
    delivery, blocked = interrupted_repair(delivery, monkeypatch)
    cfg, store, scm, agents, c = delivery
    save = store.save_delivery
    def fail(*args, **kwargs):
        if kwargs.get("owner"):
            raise StageBlocked("lost while saving resume counter", "LeaseLost")
        return save(*args, **kwargs)
    monkeypatch.setattr(store, "save_delivery", fail)
    with pytest.raises(StageBlocked, match="lost while saving resume counter") as raised:
        c.tick("demo", scm)
    assert raised.value.code == "LeaseLost"
    assert not store.db.execute("SELECT 1 FROM leases WHERE job_id=?", (blocked["job_id"],)).fetchone()
    assert scm.pushes == 1


def test_credentials_redacted_through_feedback_and_repair(credential_delivery):
    import json
    from oh_factory.redaction import Redactor, redact_text_secrets
    from test_delivery import assert_credential_free, printing_command
    cfg, store, scm, agents, c = credential_delivery
    structured = json.dumps({"region": "x", "account": "synth-cloud-0004"})
    raw = "sk-synth-model-0001\n" + json.dumps({"auth": {"token": "sk-synth-model-0001"}})
    raw += "\n" + structured + "\n" + json.dumps('tok"synth\\path-0002')
    raw += '\ninch 12" log: ' + structured + '\ninch 12" log: ' + json.dumps(structured)
    cfg.projects["demo"].checks = [printing_command(raw)]
    old = publish(credential_delivery)
    assert_credential_free(scm.draft.body)
    scm.findings = [finding(credential_delivery, body="Leaked sk-synth-model-0001 "
        + json.dumps({"cfg": {"token": "sk-synth-model-0001"}}))]
    agents.replies["diff_reviewer"] = 'Confirmed sk-synth-model-0001 ' + json.dumps('tok"synth\\path-0002') + '\nVERDICT: APPROVE'
    repair(credential_delivery)
    result = c.tick("demo", scm)
    assert result["status"] == "published", result
    assert [call[0] for call in scm.calls] == ["push", "publish", "push", "publish"]
    assert agents.calls == ["planner", "plan_reviewer", "implementer", "diff_reviewer",
                            "diff_reviewer", "implementer", "diff_reviewer"]
    for call in scm.calls:
        assert_credential_free(call)
    for _, prompt in agents.prompts:
        assert_credential_free(prompt)
    repair_prompt = agents.prompts[-2][1]
    assert all(text in repair_prompt for text in ("Finding:", "Verification:", "[REDACTED]"))
    receipt = next(iter(result["feedback_receipts"].values()))
    assert "sk-synth-model-0001" in receipt["finding"]["body"]
    assert "sk-synth-model-0001" in receipt["verification"]
    prior = result["repairs"][0]["prior_checks"]
    assert prior["results"][0]["stdout"] == raw + "\n"
    assert "sk-synth-model-0001" in prior["commands"][0]
    assert "synth-cloud-0004" in prior["results"][0]["stdout"]
    assert "sk-synth-model-0001" in prior["results"][0]["stdout"]
    assert "PASS:" in scm.draft.body and scm.draft.body.count("[REDACTED]") >= 2
    assert f"Reviewed commit: `{result['reviewed_sha']}`" in scm.draft.body
    assert result["checks"]["sha"] == result["reviewed_sha"] != old["reviewed_sha"]
    assert "synth-cloud-0004" in Redactor(()).clean(structured, redact_keys=False)
    assert "synth-cloud-0004" in redact_text_secrets(structured)
    redactor = Redactor(store.db.execute("SELECT length,digest FROM prompt_redactions"))
    assert "synth-cloud-0004" not in redactor.clean(structured, redact_keys=False)


def test_oversized_feedback_blocks_before_verifier_dispatch(credential_delivery):
    cfg, store, scm, agents, c = credential_delivery
    old = publish(credential_delivery)
    scm.findings = [finding(credential_delivery, body="x" * 210_000 + "sk-synth-model-0001")]
    calls = list(agents.calls)
    result = c.tick("demo", scm)
    assert result["error_code"] == "PromptRedactionLimit"
    assert agents.calls == calls
    assert [call[0] for call in scm.calls] == ["push", "publish"]
    assert result["checks"] == old["checks"]
    key = next(iter(result["feedback_receipts"]))
    assert store.stages(f"{result['job_id']}:feedback:{key}")[0].attempts == 0
    assert c.tick("demo", scm) is None
    assert agents.calls == calls
