"""The original defect must be absent from the exact reviewed/published commit."""
import copy
import sys
from pathlib import Path

import pytest

from test_autofix import autofix, discover_one, ready, VERIFICATION
from test_autofix_recovery import reopen
from test_delivery import delivery
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked
from oh_factory.feedback import Finding
from oh_factory.scm import git


BROKEN = 'def add(left, right):\n    # cosmetic change, still wrong\n    return left + right - 1\n'
FIXED = 'def add(left, right):\n    return left + right\n'


def prepared(autofix):
    f = autofix[0]
    f.p.checks = [f'{sys.executable} -B -c "assert True"']
    finding, number = ready(autofix, discover_one(autofix))
    return f, finding, number


@pytest.mark.parametrize("fixed", [False, True])
def test_generic_checks_cannot_publish_an_unfixed_defect(autofix, fixed):
    f, finding, number = prepared(autofix)
    _, sandbox, scm, agents, _ = autofix
    sandbox.implementation = FIXED if fixed else BROKEN
    result = f.c.submit("demo", number)
    replay = result["checks"]["autofix_replay"]
    assert replay["input"]["finding"] == finding["fingerprint"]
    assert replay["input"]["evidence_id"] == finding["evidence"]["evidence_id"]
    assert replay["input"]["sha"] == result["checks"]["sha"]
    assert replay["replays"]["hunter"]["stdout"] == ("4\n" if fixed else "3\n")
    assert replay["status"] == ("passed" if fixed else "failed")
    assert result["status"] == ("published" if fixed else "blocked")
    assert scm.pushes == scm.creates == agents.calls.count("diff_reviewer") == int(fixed)
    assert sandbox.calls == ["hunter", "verifier"]  # trusted replay needs no new model call
    assert len(sandbox.probes) == 2  # identical hunter/verifier scripts run once per source
    assert f.store.finding(finding["fingerprint"])["evidence"] == finding["evidence"]


def test_genuine_replay_failure_uses_existing_repair_budget(autofix):
    f, _, number = prepared(autofix)
    _, sandbox, scm, agents, _ = autofix
    f.p.initial_max_repairs = 3
    sandbox.implementation = BROKEN
    agents.hooks["implementer"] = lambda _: setattr(sandbox, "implementation",
                                                   FIXED if agents.calls.count("implementer") > 1 else BROKEN)
    result = f.c.submit("demo", number)
    assert result["status"] == "published", result
    receipt, = result["initial_repair"]["receipts"]
    assert receipt["stage"] == "checks"
    assert receipt["input"]["autofix_replay"]["replays"]["hunter"]["stdout"] == "3\n"
    assert result["checks"]["autofix_replay"]["replays"]["hunter"]["stdout"] == "4\n"
    assert agents.calls.count("implementer") == 2 and scm.pushes == 1


def test_distinct_saved_harnesses_are_replayed(autofix):
    f, sandbox, scm, _, _ = autofix
    sandbox.verification = {**VERIFICATION, "reproducer": "from calculator import add as plus; print(plus(2, 2))"}
    f, finding, number = prepared(autofix)
    result = f.c.submit("demo", number)
    assert result["status"] == "published", result
    receipt = result["checks"]["autofix_replay"]
    assert len(set(receipt["input"]["scripts"].values())) == 2
    assert len(sandbox.probes) == 4 and scm.pushes == 1


@pytest.mark.parametrize("field", ["sha", "evidence_id", "evidence_hash", "tree", "scripts", "export_hash", "replays"])
def test_receipt_rejects_changed_commit_or_evidence_binding(autofix, field):
    f, finding, number = prepared(autofix)
    result = f.c.submit("demo", number)
    receipt = copy.deepcopy(result["checks"]["autofix_replay"])
    workspace, sha = Path(result["workspace"]), result["reviewed_sha"]
    assert f.repaired_receipt_valid(receipt, finding, workspace, sha)
    if field in ("export_hash", "replays"):
        receipt[field] = {} if field == "replays" else "changed"
    else:
        receipt["input"][field] = "changed"
    assert not f.repaired_receipt_valid(receipt, finding, workspace, sha)


def test_restart_reuses_receipt_and_legacy_missing_receipt_backfills_before_feedback(autofix):
    f, _, number = prepared(autofix)
    result = f.c.submit("demo", number)
    f, sandbox, scm, agents, _ = reopen(autofix)
    before = len(sandbox.probes)
    assert f.c.submit("demo", number)["status"] == "published"
    assert len(sandbox.probes) == before
    data = f.store.delivery(result["job_id"])
    data["checks"].pop("autofix_replay")
    f.store.save_delivery(result["job_id"], data)
    backfilled = f.c.submit("demo", number)
    assert backfilled["checks"]["autofix_replay"]["status"] == "passed"
    assert len(sandbox.probes) == before + 1
    assert scm.pushes == scm.creates == agents.calls.count("implementer") == 1


@pytest.mark.parametrize("failure", ["IsolationUnavailable", "ProbeTimeout", "interrupt"])
def test_read_only_replay_failure_retries_without_host_drain_or_repair_charge(autofix, monkeypatch, failure):
    f, _, number = prepared(autofix)
    _, sandbox, scm, _, _ = autofix
    f.p.initial_max_repairs = 3
    def fail(*args, **kwargs):
        if failure == "interrupt":
            raise KeyboardInterrupt
        raise StageBlocked("fixture read-only replay failure", failure)
    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "reproduce", fail)
        if failure == "interrupt":
            with pytest.raises(KeyboardInterrupt):
                f.c.submit("demo", number)
            result = f.store.delivery(f"demo:issue-{number}")
        else:
            result = f.c.submit("demo", number)
            assert result["error_code"] == failure
    assert result["checks"]["status"] == "passed"
    assert not result["checks"].get("timed_out")
    assert not result["initial_repair"].get("drain_required")
    assert result["initial_repair"]["receipts"] == []
    f = reopen(autofix)[0]
    resumed = f.c.submit("demo", number)
    assert resumed["status"] == "published", resumed
    assert resumed["initial_repair"]["receipts"] == [] and scm.pushes == 1


def test_feedback_repair_cannot_reintroduce_original_defect(autofix):
    f, _, number = prepared(autofix)
    _, sandbox, scm, _, _ = autofix
    f.p.feedback.review_bots = {"qodo[bot]": 42}
    original = f.c.submit("demo", number)
    scm.findings = [Finding(scm.draft.repo, scm.draft.number, scm.draft.sha, "pr-agent", "feedback-1",
                            "Document the return value", "qodo[bot]", 42, True)]
    sandbox.implementation = BROKEN
    result = f.c.tick("demo")
    assert result["error_code"] == "CheckFailed", result
    assert result["checks"]["autofix_replay"]["status"] == "failed"
    assert scm.draft.sha == original["reviewed_sha"] and scm.pushes == 1


def test_replay_evidence_combines_streams_before_prompt_redaction():
    checks = {"results": [], "autofix_replay": {"replays": {
        "hunter": {"stdout": "first", "stderr": "second", "exit_code": 1}}}}
    shown = Delivery._check_evidence(checks)["autofix_replay"]["replays"]["hunter"]
    assert shown == {"output": "firstsecond", "exit_code": 1}


def test_export_uses_exact_commit_without_git_untracked_files_or_host_environment(autofix, monkeypatch):
    f, finding, number = prepared(autofix)
    _, sandbox, _, agents, _ = autofix
    original = sandbox.reproduce
    def inspect_source(self, *args, **kwargs):
        assert not (self.source / ".git").exists()
        assert not (self.source / "credentials.txt").exists()
        assert not (self.source / "ignored.txt").exists()
        assert (self.source / "calculator.py").read_text() == FIXED
        return original(self, *args, **kwargs)
    monkeypatch.setattr(sandbox, "reproduce", inspect_source)
    result = f.c.submit("demo", number)
    assert result["status"] == "published"
    workspace = Path(result["workspace"])
    (workspace / "credentials.txt").write_text("not a real secret")
    (workspace / ".git/info/exclude").write_text("ignored.txt\n")
    (workspace / "ignored.txt").write_text("ignored")
    # Export by exact committed SHA also excludes files that the ordinary clean gate rejects.
    receipt = {"input": result["checks"]["autofix_replay"]["input"], "status": "running", "replays": {}}
    class ReadLease:
        def check(self):
            pass
    f.reproduce_repaired(finding, workspace, result["reviewed_sha"], ReadLease(), receipt)
    assert receipt["status"] == "passed"


@pytest.mark.parametrize("kind", ["timeout", "runtime"])
def test_replay_infrastructure_result_does_not_consume_repair_round(autofix, monkeypatch, kind):
    f, _, number = prepared(autofix)
    _, sandbox, scm, _, _ = autofix
    f.p.initial_max_repairs = 3
    monkeypatch.setattr(sandbox, "reproduce", lambda *a, **kw: {
        "timeout": kind == "timeout", "exit_code": 127 if kind == "runtime" else None})
    result = f.c.submit("demo", number)
    assert result["error_code"] == ("ProbeTimeout" if kind == "timeout" else "IsolationUnavailable")
    assert result["checks"]["status"] == "passed" and not result["checks"].get("timed_out")
    assert result["initial_repair"]["receipts"] == [] and scm.pushes == 0


def test_lease_loss_during_replay_cannot_persist_success_or_publish(autofix, monkeypatch):
    f, _, number = prepared(autofix)
    _, sandbox, scm, _, _ = autofix
    original = sandbox.reproduce
    def lose(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        f.store.db.execute("UPDATE leases SET owner='other' WHERE job_id=?", (f"demo:issue-{number}",))
        f.store.db.commit()
        return result
    monkeypatch.setattr(sandbox, "reproduce", lose)
    with pytest.raises(StageBlocked) as error:
        f.c.submit("demo", number)
    assert error.value.code == "LeaseLost"
    saved = f.store.delivery(f"demo:issue-{number}")
    assert saved["checks"]["autofix_replay"]["status"] == "running"
    assert saved["checks"]["autofix_replay"]["replays"] == {} and scm.pushes == 0


def test_legacy_feedback_observation_cannot_implement_or_publish(autofix):
    from test_autofix_recovery import legacy_proof
    f, finding, number = prepared(autofix)
    _, sandbox, scm, agents, _ = autofix
    original = f.c.submit("demo", number)
    legacy_proof(f, finding["fingerprint"])
    f.p.feedback.review_bots = {"qodo[bot]": 42}
    scm.findings = [Finding(scm.draft.repo, scm.draft.number, scm.draft.sha, "pr-agent", "feedback-1",
                            "Document the return value", "qodo[bot]", 42, True)]
    before = (list(agents.calls), len(sandbox.probes), scm.pushes, scm.creates)
    observed = f.c.submit("demo", number)
    assert observed["error_code"] == "VerificationRequired"
    assert observed["feedback_pending"]
    assert (agents.calls, len(sandbox.probes), scm.pushes, scm.creates) == before


@pytest.mark.parametrize("published", [False, True])
def test_complete_legacy_evidence_replays_retained_hunter_claim(autofix, published):
    from test_autofix_recovery import erase_current_claims
    f, finding, number = prepared(autofix)
    if published:
        result = f.c.submit("demo", number)
        data = f.store.delivery(result["job_id"])
        data["checks"].pop("autofix_replay")
        f.store.save_delivery(result["job_id"], data)
    erase_current_claims(f, finding["fingerprint"], producer_changes={})
    f, sandbox, scm, agents, _ = reopen(autofix)
    legacy = f.store.finding(finding["fingerprint"])
    assert "hunter_claim" not in legacy and f._complete(legacy)
    before = len(sandbox.probes)
    if published:
        f.p.feedback.review_bots = {"qodo[bot]": 42}
        scm.findings = [Finding(scm.draft.repo, scm.draft.number, scm.draft.sha, "pr-agent", "legacy-1",
                                "Document the return value", "qodo[bot]", 42, True)]
    result = f.c.submit("demo", number)
    assert len(sandbox.probes) == before + 1
    checks = result["repairs"][-1]["prior_checks"] if published else result["checks"]
    assert checks["autofix_replay"]["status"] == "passed"
    if published:
        # The fixture implementer makes no further change, proving feedback reached
        # its existing repair gate after backfill instead of failing on old evidence.
        assert result["error_code"] == "EmptyRepair"
        assert agents.calls.count("implementer") == 2
    else:
        assert result["status"] == "published"
    assert scm.pushes == scm.creates == 1
