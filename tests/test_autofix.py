"""Credential-free functional discovery, durable admission and existing draft delivery."""

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from test_delivery import delivery
from test_feature import Tracker
from oh_factory.autofix import AutofixFactory, MARKER, allowed_path
from oh_factory.config import ApiProfile, AutofixPolicy, FactoryConfig, RoleAssignment
from oh_factory.discovery import SCRATCH, DiscoverySandbox, probe_evidence, probe_parameters, probe_program
from oh_factory.errors import StageBlocked
from oh_factory.executors import StageResult
from oh_factory.feedback import Finding
from oh_factory.scm import git
from oh_factory.state import StateStore


PROBE = "from calculator import add; print(add(2, 2))"
CANDIDATE = {"title": "Addition loses one", "paths": ["calculator.py"], "reproducer": PROBE,
             "reproduction_id": "add two positive integers", "failure_signature": "addition result off by one",
             "expected": "4\n", "actual": "3\n",
             "instructions": "Import calculator.add and call it with (2, 2)."}
SECOND_CANDIDATE = {**CANDIDATE, "reproducer": "from calculator import add; print(add(3, 2))",
                    "expected": "5\n", "actual": "4\n"}
VERIFICATION = {"reproduced": True, "explanation": "Executed add(2, 2): 3, expected 4.",
                "reproducer": PROBE, "expected_stdout": "4\n", "actual_stdout": "3\n"}
SECOND_VERIFICATION = {**VERIFICATION, "reproducer": SECOND_CANDIDATE["reproducer"],
                       "actual_stdout": SECOND_CANDIDATE["actual"], "expected_stdout": SECOND_CANDIDATE["expected"]}


@pytest.fixture
def autofix(delivery, tmp_path):
    cfg, store, _, agents, c = delivery
    p = cfg.projects["demo"]
    p.autofix = AutofixPolicy(enabled=True, allowed_paths=["calculator.py"], min_interval=0,
                              tracker_writes=True)
    for role, model in (("hunter", "gpt-6.1-sol"), ("verifier", "gpt-6-astra")):
        cfg.profiles[role] = ApiProfile(kind="api", model=model)
        p.roles[role] = RoleAssignment(profile=role)
    p.checks = [f'{sys.executable} -B -c "from calculator import add; assert add(2,2) == 4"']
    p.publication = "enabled"
    base = tmp_path / "base"
    base.mkdir()
    git(base, "init")
    git(base, "config", "user.name", "Fixture")
    git(base, "config", "user.email", "fixture@example.invalid")
    shutil.copyfile(Path(__file__).parent / "fixtures/autofix/calculator.py", base / "calculator.py")
    (base / "README").write_text("Functional addition example\n")
    git(base, "add", ".")
    git(base, "commit", "-m", "test: seed arithmetic defect")

    class SCM(Tracker):
        def find_draft(self, branch):
            return self.draft if self.draft and self.draft.branch == branch else None

        def remote_head(self, branch):
            if branch == "main":
                return git(base, "rev-parse", "HEAD")
            return super().remote_head(branch)

        def checkout(self, workspace, base_branch, branch):
            workspace.parent.mkdir(parents=True, exist_ok=True)
            git(workspace.parent, "clone", str(base), str(workspace))
            git(workspace, "config", "user.name", "Fixture")
            git(workspace, "config", "user.email", "fixture@example.invalid")
            git(workspace, "switch", "-c", branch)

    scm = SCM()
    c.scms["demo"] = scm

    class Sandbox:
        """Only injected tests run local probes. Production never uses this backend."""
        candidates = [CANDIDATE]
        verification = VERIFICATION
        models = {}
        conversations = {}
        calls = []
        probes = []
        hook = None
        implementation = "def add(left, right):\n    return left + right\n"

        def __init__(self, source, policy, deadline, env):
            self.source, self.env = Path(source), env

        def executor(self, name, profile, env):
            outer = self
            class Agent:
                def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir=None):
                    Sandbox.calls.append(name)
                    assert "PUBLISHER_SECRET" not in env
                    assert not (workspace / ".git").exists()
                    if Sandbox.hook:
                        Sandbox.hook(name)
                    cid = Sandbox.conversations.get(name, f"{name}-{uuid.uuid4()}")
                    on_conversation(cid)
                    output = Sandbox.candidates if name == "hunter" else Sandbox.verification
                    return StageResult(cid, output if isinstance(output, str) else json.dumps(output), {},
                                       {"model": Sandbox.models.get(name, model), "model_proof": {
                                           "model": Sandbox.models.get(name, model), "source": "openai-chat",
                                           "conversation_id": cid, "response_id": f"fixture-{uuid.uuid4()}"}})
            return Agent()

        def reproduce(self, script, paths, *, identity_only=False):
            command = [sys.executable, "-I", "-B", "-c",
                       probe_program(script, paths, self.source, identity_only=identity_only)]
            result = subprocess.run(command, cwd=self.source, env={}, text=True, capture_output=True, timeout=3)
            evidence = probe_evidence(script, command, str(self.source), result.returncode,
                                      result.stdout, result.stderr, False)
            Sandbox.probes.append(evidence)
            return evidence

        def parameters(self, script, paths, *, same_target_as=None):
            command = [sys.executable, "-I", "-B", "-c",
                       probe_program(script, paths, self.source, signature=True,
                                     same_target_as=same_target_as)]
            result = subprocess.run(command, cwd=self.source, env={}, text=True, capture_output=True, timeout=3)
            return probe_parameters(result.returncode, result.stdout, result.stderr, False)

    def factory(name, profile, env):
        if name != "implementer":
            return agents.factory(name, profile, env)
        class Implementer:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir=None):
                agents.calls.append(name)
                on_conversation("implementation")
                if name in agents.hooks:
                    agents.hooks[name](workspace)
                if not (workspace / "calculator.py").is_dir():
                    (workspace / "calculator.py").write_text(Sandbox.implementation)
                return StageResult("implementation", "Fixed addition", {}, {"model": model})
        return Implementer()

    c.executor_factory = factory
    return AutofixFactory(c, "demo", Sandbox), Sandbox, scm, agents, base


def discover_one(autofix):
    f = autofix[0]
    scan = f.discover()
    assert scan["status"] == "completed", scan
    findings = f.store.findings("demo")
    assert len(findings) == 1
    return findings[0]


def ready(autofix, finding):
    f, _, scm, _, _ = autofix
    finding = f.promote(finding["fingerprint"])
    number = finding["issue_number"]
    scm.issues[number] = replace(scm.issues[number], labels=(f.p.ready_label,))
    return finding, number


def test_real_defect_independently_reproduced_and_durable_replays(autofix):
    f, sandbox, scm, _, base = autofix
    finding = discover_one(autofix)
    assert finding["status"] == "verified"
    assert sandbox.probes[0]["stdout"] == "3\n" and sandbox.probes[0]["exit_code"] == 0
    assert finding["evidence"]["observed_path"] == "calculator.py"
    assert finding["evidence"]["model"] == "gpt-6-astra"
    assert finding["evidence"]["hunter_model"] == "gpt-6.1-sol"
    assert finding["evidence"]["harness_sha"] == hashlib.sha256(PROBE.encode()).hexdigest()
    assert finding["evidence"]["source_sha"] == git(base, "rev-parse", "HEAD")
    assert not git(base, "status", "--porcelain")
    assert scm.writes == scm.pushes == scm.creates == 0
    f.discover()
    f.store.close()
    f.c.store = StateStore(f.c.config.state_db)
    f = AutofixFactory(f.c, "demo", sandbox)
    f.discover()
    assert len(f.store.findings("demo")) == 1
    assert f.store.finding(finding["fingerprint"])["observations"] == 3
    assert sandbox.calls.count("verifier") == len(sandbox.probes) == 1
    f.store.close()


@pytest.mark.parametrize("probe", [PROBE, "print(3)", "import calculator; print(3)",
                                  "from calculator import add; add(2, 2); print(3)",
                                  "from helper import add; print(add(2, 2))",
                                  "from calculator import add; print(add(1, 2))",
                                  "from calculator import other; print(other(2, 2))"])
def test_corrected_negative_control_is_not_admitted(autofix, probe):
    f, sandbox, scm, _, base = autofix
    sandbox.verification = {**VERIFICATION, "reproducer": probe}
    (base / "calculator.py").write_text("def add(left,right): return left + right\n"
                                        "def other(left,right): return left + right - 1\n")
    (base / "helper.py").write_text("def add(left,right): return 3\n")
    git(base, "add", ".")
    git(base, "commit", "-m", "fix: correct addition")
    finding = discover_one(autofix)
    assert finding["status"] == "rejected" and finding["error_code"] == "NotReproduced"
    with pytest.raises(StageBlocked, match="reproduction evidence"):
        f.promote(finding["fingerprint"])
    assert scm.writes == scm.pushes == 0


def test_verifier_cannot_change_the_expected_result(autofix):
    f, sandbox, _, _, _ = autofix
    sandbox.verification = {**VERIFICATION, "expected_stdout": "5\n"}
    finding = discover_one(autofix)
    assert finding["status"] == "rejected" and finding["error_code"] == "NotReproduced"
    assert not sandbox.probes


def test_candidate_must_report_complete_stdout(autofix):
    f, sandbox, _, _, _ = autofix
    sandbox.candidates = [{**CANDIDATE, "expected": "3"}]
    assert f.discover()["attempts"] == 0
    assert not f.store.findings("demo") and not sandbox.probes


def test_promoted_discovery_yields_one_reviewed_draft(autofix):
    f, sandbox, scm, agents, _ = autofix
    finding = discover_one(autofix)
    linked = f.promote(finding["fingerprint"])
    assert not scm.issues[linked["issue_number"]].labels
    assert f.c.tick("demo") is None
    _, number = ready(autofix, finding)
    result = f.c.tick("demo")
    assert result["status"] == "published", result
    assert scm.creates == scm.pushes == 1
    rows = f.store.stages(result["job_id"])
    assert rows[-1].input_sha == result["checks"]["sha"] == result["reviewed_sha"] == scm.draft.sha
    assert rows[2].model != rows[3].model
    assert "Independent reproduction" in scm.draft.body
    assert "gpt-6-astra" in result["task"]
    f.discover()
    f.promote(finding["fingerprint"])
    f.c.submit("demo", number)
    assert len(f.store.findings("demo")) == 1
    assert scm.writes == scm.creates == scm.pushes == 1
    assert agents.calls.count("implementer") == 1


def test_reworded_and_reformatted_signal_reconciles_to_one_promoted_issue(autofix):
    f, sandbox, scm, _, _ = autofix
    formatted = "from calculator import add as invoke\nprint(invoke( 2, 2 ))\n"
    sandbox.verification = {**VERIFICATION, "reproducer": formatted}
    original = f.promote(discover_one(autofix)["fingerprint"])
    sandbox.candidates = [{**CANDIDATE, "failure_signature": "sum is one too small", "reproducer": formatted}]
    signal = f._fingerprint(sandbox.candidates[0], original["repo"], original["base"])
    assert signal == original["fingerprint"]
    assert f.discover()["findings"] == [original["fingerprint"]]
    f.store.close()
    f.c.store = StateStore(f.c.config.state_db)
    f = AutofixFactory(f.c, "demo", sandbox)
    assert f.discover()["findings"] == [original["fingerprint"]]
    assert len(sandbox.probes) == 2
    assert f.promote(signal)["issue_number"] == original["issue_number"]
    assert len(f.store.findings("demo")) == scm.writes == 1
    assert f.store.finding(original["fingerprint"])["observations"] == 3
    f.store.close()


def test_positional_and_keyword_calls_share_one_finding_and_issue(autofix):
    f, sandbox, scm, _, _ = autofix
    keywords = "from calculator import add; print(add(right=2, left=2))"
    sandbox.verification = {**VERIFICATION, "reproducer": keywords}
    original = f.promote(discover_one(autofix)["fingerprint"])
    sandbox.candidates = [{**CANDIDATE, "reproducer": keywords}]
    f.store.close()
    f.c.store = StateStore(f.c.config.state_db)
    f = AutofixFactory(f.c, "demo", sandbox)
    try:
        scan = f.discover()
        assert scan["findings"] == [original["fingerprint"]]
        assert scan["attempts"] == 0
        assert f.store.finding(original["fingerprint"])["observations"] == 2
        assert f.promote(scan["findings"][0])["issue_number"] == original["issue_number"]
        assert len(f.store.findings("demo")) == scm.writes == 1
        assert len(sandbox.probes) == 2
    finally:
        f.store.close()


@pytest.mark.parametrize("parameter", ["right=2", "*, right=2"])
def test_omitted_default_and_explicit_value_share_one_finding_and_issue(autofix, parameter):
    f, sandbox, scm, _, base = autofix
    (base / "calculator.py").write_text(f"def add(left, {parameter}): return left + right - 1\n")
    git(base, "commit", "-am", "test: seed a default argument")
    omitted = "from calculator import add; print(add(2))"
    explicit = "from calculator import add; print(add(2, right=2))"
    sandbox.candidates = [{**CANDIDATE, "reproducer": omitted}]
    sandbox.verification = {**VERIFICATION, "reproducer": explicit}
    original = f.promote(discover_one(autofix)["fingerprint"])
    sandbox.candidates = [{**CANDIDATE, "reproducer": explicit}]

    scan = f.discover()
    assert scan["findings"] == [original["fingerprint"]]
    assert scan["attempts"] == 0
    assert f.promote(scan["findings"][0])["issue_number"] == original["issue_number"]
    assert len(f.store.findings("demo")) == scm.writes == 1
    assert len(sandbox.probes) == 2


def test_verifier_cannot_substitute_a_different_value_for_the_default(autofix):
    _, sandbox, _, _, base = autofix
    (base / "calculator.py").write_text("def add(left, right=2): return left + right\n")
    git(base, "commit", "-am", "test: correct addition with a default argument")
    sandbox.candidates = [{**CANDIDATE, "reproducer": "from calculator import add; print(add(2))"}]
    sandbox.verification = {**VERIFICATION, "reproducer": "from calculator import add; print(add(2, right=1))"}

    finding = discover_one(autofix)
    assert finding["status"] == "rejected" and finding["error_code"] == "NotReproduced"
    assert len(sandbox.probes) == 2


def test_different_bound_arguments_remain_distinct(autofix):
    f, sandbox, _, _, _ = autofix
    original = discover_one(autofix)
    other = "from calculator import add; print(add(right=1, left=3))"
    sandbox.candidates = [{**CANDIDATE, "reproducer": other}]
    sandbox.verification = {**VERIFICATION, "reproducer": other}
    scan = f.discover()
    assert scan["attempts"] == 1
    assert scan["findings"] != [original["fingerprint"]]
    assert [finding["status"] for finding in f.store.findings("demo")] == ["verified", "verified"]


def test_reexported_function_shares_one_finding_and_issue(autofix):
    f, sandbox, scm, _, base = autofix
    (base / "public_api.py").write_text("from calculator import add as total\n")
    git(base, "add", "public_api.py")
    git(base, "commit", "-m", "test: re-export calculator function")
    reexport = "from public_api import total; print(total(right=2, left=2))"
    original = f.promote(discover_one(autofix)["fingerprint"])
    sandbox.candidates = [{**CANDIDATE, "reproducer": reexport}]
    sandbox.verification = {**VERIFICATION, "reproducer": reexport}
    f.store.close()
    f.c.store = StateStore(f.c.config.state_db)
    f = AutofixFactory(f.c, "demo", sandbox)
    try:
        scan = f.discover()
        assert scan["findings"] == [original["fingerprint"]] and scan["attempts"] == 0
        assert f.promote(scan["findings"][0])["issue_number"] == original["issue_number"]
        assert len(f.store.findings("demo")) == scm.writes == 1
        assert len(sandbox.probes) == 1
    finally:
        f.store.close()


@pytest.mark.parametrize("target", ["add", "other"])
def test_verifier_reexport_must_resolve_to_the_reported_function(autofix, target):
    _, sandbox, _, _, base = autofix
    with (base / "calculator.py").open("a") as calculator:
        calculator.write("\ndef other(left, right): return 3\n")
    (base / "public_api.py").write_text(f"from calculator import {target} as add\n")
    git(base, "add", ".")
    git(base, "commit", "-m", "test: expose alternate calculator function")
    sandbox.verification = {**VERIFICATION, "reproducer": "from public_api import add; print(add(2, 2))"}
    finding = discover_one(autofix)
    if target == "add":
        assert finding["status"] == "verified"
        assert sandbox.probes[0]["observed_path"] == "calculator.py"
    else:
        assert finding["error_code"] == "NotReproduced"
        assert len(sandbox.probes) == 2


def test_reexport_cannot_mask_corrected_function_through_import_order(autofix):
    _, sandbox, _, _, base = autofix
    (base / "calculator.py").write_text("def add(left, right): return left + right\n"
                                       "def other(left, right): return 3\n")
    (base / "public_api.py").write_text(
        "import sys\n"
        "if 'calculator' in sys.modules:\n"
        "    from calculator import add\n"
        "else:\n"
        "    from calculator import other as add\n"
    )
    git(base, "add", ".")
    git(base, "commit", "-m", "test: expose import-order dependent alias")
    sandbox.verification = {**VERIFICATION, "reproducer": "from public_api import add; print(add(2, 2))"}

    finding = discover_one(autofix)
    assert finding["error_code"] == "NotReproduced"
    assert sandbox.probes[0]["stdout"] == "4\n"


def test_ordinary_ready_label_uses_existing_delivery(autofix):
    f, _, scm, _, _ = autofix
    scm.add(3, "Fix add(2,2) to return 4.")
    assert f.c.tick("demo")["status"] == "published"
    assert f.c.tick("demo")["status"] == "published"  # The first feedback poll records CI.
    assert f.c.tick("demo") is None
    assert scm.creates == scm.pushes == 1


@pytest.mark.parametrize("models,conversations,code", [
    ({"verifier": "gpt-6.1-sol"}, {}, "ModelConflict"),
    ({"verifier": "openai/gpt-6.1-sol"}, {}, "ModelConflict"),
    ({"verifier": None}, {}, "ModelConflict"),
    ({"hunter": None}, {}, "ModelConflict"),
    ({"hunter": "same", "verifier": "same"}, {}, "ModelConflict"),
    ({}, {"hunter": "same", "verifier": "same"}, "ModelConflict"),
])
def test_effective_model_and_conversation_independence(autofix, models, conversations, code):
    f, sandbox, _, _, _ = autofix
    sandbox.models, sandbox.conversations = models, conversations
    scan = f.discover()
    findings = f.store.findings("demo")
    result = findings[0] if findings else scan
    assert result["error_code"] == code
    assert not sandbox.probes


@pytest.mark.parametrize("verification", ["VERDICT: APPROVE", {},
    {**VERIFICATION, "reproduced": False},
    {**VERIFICATION, "reproducer": "import missing_package_xyz"},
    {**VERIFICATION, "actual_stdout": "4\n"},
    {**VERIFICATION, "reproducer": "raise SystemExit(1)"},
])
def test_evidence_free_or_setup_failures_reject(autofix, verification):
    f, sandbox, scm, _, _ = autofix
    sandbox.verification = verification
    finding = discover_one(autofix)
    assert finding["status"] == "rejected"
    assert scm.writes == 0


def test_duplicate_candidates_and_caps(autofix):
    f, sandbox, _, _, _ = autofix
    f.p.autofix.max_candidates = 3
    f.p.autofix.max_verifications = 1
    sandbox.candidates = [CANDIDATE, {**CANDIDATE, "title": "Different title"},
                          SECOND_CANDIDATE, {**CANDIDATE, "reproducer": PROBE.replace("2, 2", "4, 2")}]
    scan = f.discover()
    assert scan["status"] == "completed"
    assert scan["attempts"] == 1 and scan["index"] == 3
    findings = f.store.findings("demo")
    assert len(findings) == 2
    assert findings[0]["observations"] == 2
    assert findings[1]["status"] == "rejected" and findings[1]["error_code"] == "DiscoveryBudget"
    assert sandbox.calls == ["hunter", "verifier"]


@pytest.mark.parametrize("field", ["max_candidates", "max_verifications", "max_outstanding"])
def test_zero_caps_dispatch_nothing(autofix, field):
    f, sandbox, _, _, _ = autofix
    setattr(f.policy, field, 0)
    assert f.discover()["status"] == "backpressure"
    assert not sandbox.calls


def test_interval_and_outstanding_backpressure_survive_restart(autofix):
    f, sandbox, _, _, _ = autofix
    f.policy.min_interval = 3600
    scan = f.discover()
    assert f.discover()["id"] == scan["id"]
    assert sandbox.calls.count("hunter") == 1
    f.policy.min_interval = 0
    f.policy.max_outstanding = 1
    saved = f.store.autofix_scan("demo")
    saved["next_scan"] = 0
    reservation = ("test", "owner")
    f.store.claim(*reservation, 60)
    f.store.save_scan("demo", saved, reservation)
    assert f.discover()["status"] == "backpressure"
    f.store.release(*reservation)


def test_closed_issue_releases_outstanding_slot(autofix):
    f, sandbox, scm, _, _ = autofix
    f.policy.max_outstanding = 1
    finding, number = ready(autofix, discover_one(autofix))
    assert f.discover()["status"] == "backpressure"
    scm.issues[number] = replace(scm.issues[number], open=False)
    sandbox.candidates = [SECOND_CANDIDATE]
    sandbox.verification = SECOND_VERIFICATION
    assert f.discover()["status"] == "completed"
    assert f.store.finding(finding["fingerprint"])["status"] == "resolved"
    assert sum(item["status"] == "verified" for item in f.store.findings("demo")) == 1


def test_reopened_ready_issue_resumes_delivery(autofix):
    f, sandbox, scm, agents, _ = autofix
    f.policy.max_outstanding = 1
    original, number = ready(autofix, discover_one(autofix))
    open_issue = scm.issues[number]
    agents.hooks["implementer"] = lambda _: scm.issues.update({number: replace(open_issue, open=False)})
    assert f.c.tick("demo")["error_code"] == "IneligibleIssue"
    f.discover()
    assert f.store.finding(original["fingerprint"])["status"] == "resolved"
    assert f.c.tick("demo") is None

    scm.issues[number] = open_issue
    del agents.hooks["implementer"]
    assert f.discover()["status"] == "backpressure"
    assert f.store.finding(original["fingerprint"])["status"] == "verified"
    result = f.c.tick("demo")
    assert result["status"] == "published", result
    assert scm.creates == scm.pushes == len(sandbox.probes) == agents.calls.count("implementer") == 1


def test_unlinked_stale_finding_reverifies_under_same_identity(autofix):
    f, sandbox, _, _, base = autofix
    f.policy.max_outstanding = 1
    original = discover_one(autofix)
    (base / "README").write_text("Updated example\n")
    git(base, "add", "README")
    git(base, "commit", "-m", "docs: update the example")
    refreshed = discover_one(autofix)
    assert refreshed["fingerprint"] == original["fingerprint"]
    assert refreshed["source_sha"] != original["source_sha"]
    assert refreshed["status"] == "verified"
    assert len(sandbox.probes) == 2


@pytest.mark.parametrize("linked", [False, True])
def test_new_output_replaces_stale_observation(autofix, linked):
    f, sandbox, scm, _, base = autofix
    f.policy.max_outstanding = 1
    original = discover_one(autofix)
    if linked:
        original, _ = ready(autofix, original)
    (base / "calculator.py").write_text("def add(left, right): return left + right - 2\n")
    git(base, "commit", "-am", "test: change defective output")
    sandbox.candidates = [{**CANDIDATE, "actual": "2\n"}]
    sandbox.verification = {**VERIFICATION, "actual_stdout": "2\n"}
    refreshed = discover_one(autofix)
    assert refreshed["fingerprint"] == original["fingerprint"]
    assert refreshed["source_sha"] == git(base, "rev-parse", "HEAD")
    assert refreshed["status"] == "verified"
    assert refreshed["candidate"]["actual"] == refreshed["evidence"]["stdout"] == "2\n"
    assert f.promote(refreshed["fingerprint"])["issue_number"]
    assert scm.writes == 1


def test_stale_reviewed_dry_run_refreshes_before_publishing(autofix):
    f, _, scm, _, base = autofix
    f.policy.max_outstanding = 1
    _, number = ready(autofix, discover_one(autofix))
    f.p.publication = "dry-run"
    old = f.c.submit("demo", number)
    assert old["status"] == "dry-run"
    assert scm.pushes == scm.creates == 0

    (base / "README").write_text("Updated example\n")
    git(base, "commit", "-am", "docs: advance base")
    f.p.publication = "enabled"
    assert f.discover()["attempts"] == 1
    result = f.c.tick("demo")
    assert result["status"] == "published", result
    assert result["base_sha"] == git(base, "rev-parse", "HEAD")
    assert result["reviewed_sha"] == scm.draft.sha != old["reviewed_sha"]
    assert f.store.stages(result["job_id"])[-1].input_sha == result["reviewed_sha"]
    assert scm.creates == scm.pushes == 1


@pytest.mark.parametrize("failure", ["CheckFailed", "ApiAuthRequired"])
def test_stale_delivery_failure_refreshes_before_publishing(autofix, failure):
    f, sandbox, scm, agents, base = autofix
    f.policy.max_outstanding = 1
    original, number = ready(autofix, discover_one(autofix))
    passing_checks = f.p.checks
    def auth_failure(_):
        raise StageBlocked("fixture credentials rejected", failure)

    if failure == "CheckFailed":
        f.p.checks = ["exit 1"]
    else:
        agents.hooks["planner"] = auth_failure
    blocked = f.c.tick("demo")
    assert blocked["error_code"] == failure
    assert scm.creates == scm.pushes == 0
    f.p.checks = passing_checks
    agents.hooks.pop("planner", None)
    assert f.c.tick("demo") is None
    assert agents.calls.count("planner") == 1

    (base / "README").write_text("Updated example\n")
    git(base, "commit", "-am", "docs: advance base")
    with pytest.raises(StageBlocked) as exc:
        f.c.submit("demo", number)
    assert exc.value.code == "StaleVerification"
    assert f.discover()["attempts"] == 1

    result = f.c.submit("demo", number) if failure == "ApiAuthRequired" else f.c.tick("demo")
    assert result["status"] == "published", result
    assert result["job_id"] == blocked["job_id"]
    assert result["base_sha"] == git(base, "rev-parse", "HEAD") != original["source_sha"]
    assert result["checks"]["status"] == "passed"
    review = f.store.stages(result["job_id"])[-1]
    assert review.input_sha == result["checks"]["sha"] == result["reviewed_sha"] == scm.draft.sha
    assert scm.writes == scm.creates == scm.pushes == 1
    assert len(sandbox.probes) == agents.calls.count("planner") == 2


@pytest.mark.parametrize("narrow_before_promotion", [False, True])
def test_reverification_preserves_promoted_scope(autofix, narrow_before_promotion):
    f, _, scm, agents, base = autofix
    if narrow_before_promotion:
        f.policy.allowed_paths.append("README")
    finding = discover_one(autofix)
    f.policy.allowed_paths = ["calculator.py"]
    _, number = ready(autofix, finding)
    (base / "README").write_text("Updated example\n")
    git(base, "commit", "-am", "docs: advance base")
    f.policy.allowed_paths.append("README")
    assert f.discover()["attempts"] == 1
    assert f.store.finding(finding["fingerprint"])["allowed_paths"] == ["calculator.py"]

    agents.hooks["implementer"] = lambda ws: (ws / "README").write_text("Outside approved scope\n")
    result = f.c.submit("demo", number)
    assert result["error_code"] == "PathNotAllowed", result
    assert scm.creates == scm.pushes == 0


def test_publication_rechecks_current_path_policy_after_review(autofix):
    f, _, scm, agents, _ = autofix
    f.policy.allowed_paths.append("README")
    _, number = ready(autofix, discover_one(autofix))
    agents.hooks["implementer"] = lambda ws: (ws / "README").write_text("Originally in scope\n")
    agents.hooks["diff_reviewer"] = lambda _: f.policy.allowed_paths.remove("README")
    result = f.c.submit("demo", number)
    assert result["error_code"] == "PathNotAllowed", result
    assert scm.creates == scm.pushes == 0


def test_published_draft_keeps_polling_feedback_after_base_advances(autofix):
    f, _, scm, agents, base = autofix
    f.policy.max_outstanding = 1
    _, number = ready(autofix, discover_one(autofix))
    original = f.c.submit("demo", number)
    assert original["status"] == "published"

    (base / "README").write_text("Updated example\n")
    git(base, "commit", "-am", "docs: advance base")
    scm.ci = "success"
    assert f.c.submit("demo", number)["ci"] == {"sha": original["reviewed_sha"], "status": "success"}
    scm.ci = "pending"
    result = f.c.tick("demo")
    assert result["ci"] == {"sha": original["reviewed_sha"], "status": "pending"}
    assert result["draft_url"] == original["draft_url"]
    assert scm.creates == scm.pushes == agents.calls.count("implementer") == 1


def test_published_draft_repairs_on_same_branch_after_base_advances(autofix):
    f, sandbox, scm, _, base = autofix
    f.p.feedback.review_bots = {"qodo[bot]": 42}
    _, number = ready(autofix, discover_one(autofix))
    original = f.c.submit("demo", number)
    assert original["status"] == "published"

    (base / "README").write_text("Updated example\n")
    git(base, "commit", "-am", "docs: advance base")
    scm.findings = [Finding(scm.draft.repo, scm.draft.number, scm.draft.sha, "pr-agent",
                            "feedback-1", "Document add's return value.", "qodo[bot]", 42, True)]
    sandbox.implementation = 'def add(left, right):\n    """Return the sum."""\n    return left + right\n'
    result = f.c.tick("demo")
    assert result["status"] == "published", result
    assert result["base_sha"] == original["base_sha"]
    assert result["reviewed_sha"] == scm.draft.sha != original["reviewed_sha"]
    assert result["draft_number"] == original["draft_number"]
    assert f.store.stages(result["job_id"])[-1].input_sha == result["reviewed_sha"]
    assert scm.creates == scm.updates == 1 and scm.pushes == 2


@pytest.mark.parametrize("fixed", [False, True])
def test_stale_linked_finding_refreshes_at_capacity(autofix, fixed):
    f, sandbox, scm, agents, base = autofix
    f.policy.max_outstanding = f.policy.max_verifications = 1
    original, number = ready(autofix, discover_one(autofix))
    if fixed:
        (base / "calculator.py").write_text("def add(left, right): return left + right\n")
    else:
        (base / "README").write_text("Updated example\n")
    git(base, "add", ".")
    git(base, "commit", "-m", "test: advance base")
    assert f.c.tick("demo") is None

    scan = f.discover()
    assert scan["status"] == "completed" and scan["attempts"] == 1
    assert scan["max_new"] == 0
    assert sandbox.calls == ["hunter", "verifier", "verifier"]
    refreshed = f.store.finding(original["fingerprint"])
    assert refreshed["issue_number"] == number
    assert refreshed["issue_snapshot"] == original["issue_snapshot"]
    assert refreshed["source_sha"] == git(base, "rev-parse", "HEAD")
    assert f.discover()["status"] == "backpressure"
    if fixed:
        assert refreshed["error_code"] == "NotReproduced"
        assert f.c.tick("demo") is None
        assert scm.creates == 0
    else:
        assert refreshed["evidence"]["model"] == "gpt-6-astra"
        result = f.c.tick("demo")
        assert result["status"] == "published", result
        assert result["base_sha"] == refreshed["source_sha"]
        assert result["reviewed_sha"] == scm.draft.sha
        f.c.submit("demo", number)
        assert scm.creates == agents.calls.count("implementer") == 1
    assert scm.writes == 1


def test_base_advancing_during_checkout_can_refresh_before_stages(autofix, monkeypatch):
    f, _, scm, agents, base = autofix
    f.policy.max_outstanding = 1
    _, number = ready(autofix, discover_one(autofix))
    checkout = scm.checkout

    def advance(workspace, base_branch, branch):
        (base / "README").write_text("Updated during checkout\n")
        git(base, "add", "README")
        git(base, "commit", "-m", "test: advance base during checkout")
        checkout(workspace, base_branch, branch)

    monkeypatch.setattr(scm, "checkout", advance)
    blocked = f.c.tick("demo")
    assert blocked["error_code"] == "StaleVerification"
    assert not f.store.stages(f"demo:issue-{number}")
    monkeypatch.setattr(scm, "checkout", checkout)

    assert f.discover()["attempts"] == 1
    result = f.c.tick("demo")
    assert result["status"] == "published", result
    assert result["base_sha"] == git(base, "rev-parse", "HEAD")
    assert scm.creates == scm.writes == agents.calls.count("implementer") == 1


@pytest.mark.parametrize("after_push", [False, True])
def test_base_advancing_after_stages_start_restarts_on_fresh_evidence(autofix, monkeypatch, after_push):
    f, sandbox, scm, agents, base = autofix
    f.policy.max_outstanding = 1
    original, number = ready(autofix, discover_one(autofix))

    def advance(_):
        (base / "README").write_text("Updated during delivery\n")
        git(base, "add", "README")
        git(base, "commit", "-m", "test: advance base during delivery")

    push = scm.push
    if after_push:
        def push_and_advance(*args):
            push(*args)
            advance(None)
        monkeypatch.setattr(scm, "push", push_and_advance)
    else:
        agents.hooks["implementer"] = advance
    blocked = f.c.tick("demo")
    assert blocked["error_code"] == "StaleVerification", blocked
    assert scm.creates == 0
    old_review = f.store.stages(blocked["job_id"])[-1]
    assert old_review.status == "completed"
    agents.hooks.pop("implementer", None)
    monkeypatch.setattr(scm, "push", push)

    assert f.discover()["attempts"] == 1
    result = f.c.tick("demo")
    assert result["status"] == "published", result
    assert result["job_id"] == blocked["job_id"] == f"demo:issue-{number}"
    assert result["base_sha"] == git(base, "rev-parse", "HEAD") != original["source_sha"]
    new_review = f.store.stages(result["job_id"])[-1]
    assert new_review.input_sha == result["checks"]["sha"] == result["reviewed_sha"] == scm.draft.sha
    assert new_review.input_sha != old_review.input_sha and new_review.attempts == 2
    assert len(f.store.attempt_log(result["job_id"], "diff_reviewer")) == 2
    assert scm.creates == scm.writes == 1
    assert scm.pushes == 1 + after_push
    assert len(sandbox.probes) == agents.calls.count("implementer") == 2


def test_budget_deferred_candidate_can_use_next_scan(autofix):
    f, sandbox, _, _, _ = autofix
    f.policy.max_verifications = 1
    sandbox.candidates = [CANDIDATE, SECOND_CANDIDATE]
    assert f.discover()["attempts"] == 1
    sandbox.verification = SECOND_VERIFICATION
    assert f.discover()["attempts"] == 1
    assert len(sandbox.probes) == 2
    assert all(finding["status"] == "verified" for finding in f.store.findings("demo"))


@pytest.mark.parametrize("code", ["ACPStartupTimeout", "ApiAuthRequired", "ACPAuthRequired"])
def test_verifier_infrastructure_failure_retries_on_same_source_next_scan(autofix, code):
    f, sandbox, _, _, _ = autofix
    f.policy.max_verifications = 1
    sandbox.candidates = [CANDIDATE, CANDIDATE]

    def unavailable(name):
        if name == "verifier":
            raise StageBlocked("fixture verifier unavailable", code)

    sandbox.hook = unavailable
    failed = f.discover()
    assert failed["status"] == "completed" and failed["attempts"] == 1
    fingerprint, = failed["findings"]
    original = f.store.finding(fingerprint)
    assert original["status"] == "rejected" and original["error_code"] == code
    assert not sandbox.probes
    sandbox.hook = None

    retried = f.discover()
    assert retried["findings"] == [fingerprint] and retried["attempts"] == 1
    verified = f.store.finding(fingerprint)
    assert verified["status"] == "verified" and "error_code" not in verified
    assert verified["source_sha"] == original["source_sha"]
    assert sandbox.calls.count("verifier") == 2 and len(sandbox.probes) == 1


def test_corrected_affected_path_retries_unverified_finding_on_same_source(autofix):
    f, sandbox, scm, _, _ = autofix
    f.policy.allowed_paths.append("README")
    f.policy.max_verifications = 1
    sandbox.candidates = [{**CANDIDATE, "paths": ["README"]}]
    rejected = discover_one(autofix)
    assert rejected["error_code"] == "NotReproduced"
    assert sandbox.probes[0]["exit_code"] != 0
    assert f.discover()["attempts"] == 0

    sandbox.candidates = [CANDIDATE, CANDIDATE]
    scan = f.discover()
    assert scan["findings"] == [rejected["fingerprint"]] and scan["attempts"] == 1
    verified = f.store.finding(rejected["fingerprint"])
    assert verified["status"] == "verified" and verified["source_sha"] == rejected["source_sha"]
    assert verified["candidate"]["paths"] == [verified["evidence"]["observed_path"]] == ["calculator.py"]
    _, number = ready(autofix, verified)
    assert f.c.submit("demo", number)["status"] == "published"
    assert scm.writes == scm.creates == 1


def test_shared_capacity_and_overlapping_scan_reservations(autofix):
    f, sandbox, _, _, _ = autofix
    f.c.config.max_active = 1
    assert f.store.claim("delivery", "other", 60, project="demo", global_limit=1, project_limit=2)
    assert f.discover() is None
    f.store.release("delivery", "other")
    assert f.store.claim("autofix:demo:scan", "other", 60)
    assert f.discover() is None
    f.store.release("autofix:demo:scan", "other")
    assert not sandbox.calls
    f.discover()
    # Discovery released its capacity before the ordinary delivery admission.
    assert f.store.claim("delivery", "other", 60, project="demo", global_limit=1, project_limit=2)
    f.store.release("delivery", "other")


def test_deadline_stops_active_role_and_cannot_replenish_on_restart(autofix):
    f, sandbox, _, _, _ = autofix
    f.policy.deadline_seconds = .15
    sandbox.hook = lambda name: time.sleep(.5)
    scan = f.discover()
    assert scan["status"] == "blocked" and scan["error_code"] == "DiscoveryDeadline"
    assert not sandbox.probes
    # A crashed scan remains subject to its original deadline, even with a larger new policy.
    scan["status"] = "running"
    reservation = ("autofix:demo:scan", "owner")
    f.store.claim(*reservation, 60)
    f.store.save_scan("demo", scan, reservation)
    f.store.release(*reservation)
    f.policy.deadline_seconds = 600
    assert f.discover()["error_code"] == "DiscoveryDeadline"
    assert sandbox.calls.count("hunter") <= 1


def test_interrupted_verifier_does_not_get_another_attempt(autofix):
    f, sandbox, _, _, _ = autofix
    def interrupt(name):
        if name == "verifier":
            raise KeyboardInterrupt
    sandbox.hook = interrupt
    with pytest.raises(KeyboardInterrupt):
        f.discover()
    saved = f.store.autofix_scan("demo")
    assert saved["attempts"] == saved["index"] == 1
    sandbox.hook = None
    f.discover()
    assert sandbox.calls.count("verifier") == 1
    finding = f.store.findings("demo")[0]
    assert finding["status"] == "rejected" and finding["error_code"] == "VerificationInterrupted"
    with pytest.raises(StageBlocked):
        f.promote(finding["fingerprint"])


def test_scan_lease_loss_cannot_save_result(autofix):
    f, sandbox, _, _, _ = autofix
    def lose(name):
        if name == "hunter":
            f.store.db.execute("UPDATE leases SET owner='other' WHERE job_id='autofix:demo:scan'")
            f.store.db.commit()
    sandbox.hook = lose
    with pytest.raises(StageBlocked, match="lease ownership lost"):
        f.discover()
    assert f.store.autofix_scan("demo")["status"] == "running"
    assert not f.store.findings("demo")


def test_promotion_crash_reconciles_one_unlabeled_issue(autofix):
    f, _, scm, _, _ = autofix
    finding = discover_one(autofix)
    scm.crash = True
    with pytest.raises(KeyboardInterrupt):
        f.promote(finding["fingerprint"])
    assert scm.writes == 1
    assert f.c.tick("demo") is None
    linked = f.promote(finding["fingerprint"])
    assert linked["issue_number"] and scm.writes == 1
    assert not scm.issues[linked["issue_number"]].labels


@pytest.mark.parametrize("stored", [False, True])
def test_stale_promotion_intent_reconciles_or_releases_capacity(autofix, monkeypatch, stored):
    f, _, scm, _, base = autofix
    f.policy.max_outstanding = 1
    original = discover_one(autofix)
    create = scm.create_issue

    def fail_creation(title, body):
        if stored:
            create(title, body)
        raise RuntimeError("tracker write failed")

    monkeypatch.setattr(scm, "create_issue", fail_creation)
    with pytest.raises(RuntimeError, match="tracker write failed"):
        f.promote(original["fingerprint"])
    assert f.store.finding(original["fingerprint"])["promotion_intent"] == "create"
    monkeypatch.setattr(scm, "create_issue", create)

    (base / "README").write_text("Updated example\n")
    git(base, "commit", "-am", "docs: advance base")
    refreshed = discover_one(autofix)
    assert refreshed["status"] == "verified"
    assert refreshed["fingerprint"] == original["fingerprint"]
    assert refreshed["source_sha"] != original["source_sha"]
    assert bool(refreshed.get("issue_number")) == stored
    assert bool(refreshed.get("promotion_intent")) == stored
    assert f.promote(original["fingerprint"])["issue_number"]
    assert scm.writes == len(scm.issues) == 1


def test_promotion_rejects_stale_finding_after_another_fills_the_slot(autofix):
    f, sandbox, scm, _, base = autofix
    f.policy.max_outstanding = 1
    old = discover_one(autofix)
    (base / "README").write_text("Changed\n")
    git(base, "add", "README")
    git(base, "commit", "-m", "docs: advance base")
    sandbox.candidates, sandbox.verification = [SECOND_CANDIDATE], SECOND_VERIFICATION
    assert f.discover()["attempts"] == 1
    current = next(finding for finding in f.store.findings("demo") if finding["fingerprint"] != old["fingerprint"])
    f.promote(current["fingerprint"])
    with pytest.raises(StageBlocked) as err:
        f.promote(old["fingerprint"])
    assert err.value.code == "StaleVerification"
    assert scm.writes == len(scm.issues) == 1
    assert not f.store.finding(old["fingerprint"]).get("promotion_intent")


def test_promotion_rechecks_capacity_when_policy_changes(autofix):
    f, sandbox, scm, _, _ = autofix
    f.policy.max_outstanding = 2
    f.promote(discover_one(autofix)["fingerprint"])
    sandbox.candidates, sandbox.verification = [SECOND_CANDIDATE], SECOND_VERIFICATION
    assert f.discover()["attempts"] == 1
    unlinked = next(finding for finding in f.store.findings("demo") if not finding.get("issue_number"))
    f.policy.max_outstanding = 1
    with pytest.raises(StageBlocked) as err:
        f.promote(unlinked["fingerprint"])
    assert err.value.code == "DiscoveryBudget"
    assert scm.writes == len(scm.issues) == 1
    assert not f.store.finding(unlinked["fingerprint"]).get("promotion_intent")


def test_existing_labeled_issue_attaches_once_and_conflicting_sources_block(autofix):
    f, _, scm, _, _ = autofix
    finding = discover_one(autofix)
    scm.add(3, "Fix add(2,2) to return 4.")
    linked = f.promote(finding["fingerprint"], 3)
    assert linked["delivery_job"] == "demo:issue-3" and scm.writes == 0
    with pytest.raises(StageBlocked, match="another issue"):
        f.promote(finding["fingerprint"], 4)
    assert f.c.tick("demo")["status"] == "published"
    assert scm.creates == scm.pushes == 1


def test_unregistered_marked_issue_cannot_bypass_intake(autofix):
    f, _, scm, _, _ = autofix
    scm.add(3, MARKER + "a" * 64 + " -->")
    with pytest.raises(StageBlocked) as err:
        f.c.submit("demo", 3)
    assert err.value.code == "FindingUnregistered"
    assert f.c.tick("demo") is None


def test_tracker_writes_are_separate_opt_in(autofix):
    f, _, scm, _, _ = autofix
    finding = discover_one(autofix)
    f.policy.tracker_writes = False
    with pytest.raises(StageBlocked) as err:
        f.promote(finding["fingerprint"])
    assert err.value.code == "TrackerWritesDisabled" and scm.writes == 0


@pytest.mark.parametrize("mutation,code", [
    ("source", "StaleVerification"), ("requirements", "RequirementsChanged"),
    ("label", "IneligibleIssue"), ("paths", "PathNotAllowed"),
])
def test_admission_rechecks_evidence_and_approval(autofix, mutation, code):
    f, _, scm, _, base = autofix
    finding, number = ready(autofix, discover_one(autofix))
    if mutation == "source":
        (base / "README").write_text("Changed\n")
        git(base, "add", ".")
        git(base, "commit", "-m", "docs: change source input")
    elif mutation == "requirements":
        scm.issues[number] = replace(scm.issues[number], body="different requirements")
    elif mutation == "label":
        scm.issues[number] = replace(scm.issues[number], labels=())
    else:
        f.policy.allowed_paths = ["other"]
    with pytest.raises(StageBlocked) as err:
        f.c.submit("demo", number)
    assert err.value.code == code
    assert scm.pushes == scm.creates == 0


def test_tick_skips_stale_finding_and_delivers_next_ready_issue(autofix):
    f, _, scm, _, base = autofix
    _, number = ready(autofix, discover_one(autofix))
    scm.add(3, "Fix add(2, 2) to return 4.")
    (base / "README").write_text("Changed\n")
    git(base, "add", "README")
    git(base, "commit", "-m", "docs: update source input")
    assert f.c.tick("demo")["job_id"] == "demo:issue-3"
    assert f.store.delivery(f"demo:issue-{number}") is None
    assert scm.creates == 1


@pytest.mark.parametrize("path", ["/etc/passwd", "../calculator.py", "lib/../calculator.py",
                                    "calculator.py/../README", "calculator.pyx", ".git/config"])
def test_candidate_paths_reject_escape_and_lookalikes(autofix, path):
    f, sandbox, _, _, _ = autofix
    sandbox.candidates = [{**CANDIDATE, "paths": [path]}]
    assert f.discover()["status"] == "completed"
    assert not f.store.findings("demo") and not sandbox.probes


@pytest.mark.parametrize("change", ["outside", "rename", "symlink", "delete", "file_to_directory"])
def test_actual_diff_is_scoped_before_coordinator_commit(autofix, change):
    f, _, scm, agents, _ = autofix
    _, number = ready(autofix, discover_one(autofix))
    def edit(ws):
        if change == "outside":
            (ws / "calculator.pyx").write_text("outside")
        elif change == "rename":
            (ws / "README").rename(ws / "moved")
        elif change == "delete":
            (ws / "README").unlink()
        elif change == "file_to_directory":
            (ws / "calculator.py").unlink()
            (ws / "calculator.py").mkdir()
            (ws / "calculator.py" / "extra").write_text("outside")
        else:
            (ws / "calculator.py").unlink()
            (ws / "calculator.py").symlink_to(ws / "README")
    agents.hooks["implementer"] = edit
    result = f.c.submit("demo", number)
    assert result["error_code"] == "PathNotAllowed", result
    assert scm.pushes == scm.creates == 0
    assert git(Path(result["workspace"]), "rev-parse", "HEAD") == result["base_sha"]


def test_allowed_file_deletion_and_prefix_boundary(autofix):
    assert allowed_path("src/file.py", ["src/"])
    assert not allowed_path("src-other/file.py", ["src"])
    f, _, scm, _, _ = autofix
    finding, _ = ready(autofix, discover_one(autofix))
    ws = Path(f.p.workspace) / "path-test"
    scm.checkout(ws, "main", "factory/path-test")
    (ws / "calculator.py").unlink()
    f.check_diff(finding, ws, git(ws, "rev-parse", "HEAD"))


def test_escaping_source_symlink_never_reaches_agent(autofix):
    f, sandbox, _, _, base = autofix
    (base / "leak").symlink_to("/etc/passwd")
    git(base, "add", ".")
    git(base, "commit", "-m", "test: add escaping link")
    assert f.discover()["error_code"] == "PathNotAllowed"
    assert not sandbox.calls


def test_concurrent_observations_have_one_canonical_record(autofix):
    f = autofix[0]
    finding = discover_one(autofix)
    def observe(index):
        store = StateStore(f.store.path)
        reservation = (f"observer:{index}", str(index))
        try:
            assert store.claim(*reservation, 30)
            return store.save_finding(finding, reservation, observation=True)
        finally:
            store.release(*reservation)
            store.close()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(observe, range(8)))
    saved = f.store.findings("demo")
    assert len(saved) == 1 and saved[0]["observations"] == 9
    assert saved[0]["evidence"] == finding["evidence"]


@pytest.mark.parametrize("paths", [["/tmp"], [".."], ["src/../lib"], ["src/*"], [".git"], []])
def test_config_requires_explicit_safe_paths(paths):
    with pytest.raises(ValidationError):
        AutofixPolicy(enabled=True, allowed_paths=paths)


def test_config_validates_role_models_and_preserves_delivery_stages(autofix):
    f = autofix[0]
    data = f.c.config.model_dump()
    assert len(FactoryConfig.model_validate(data).projects["demo"].stages) == 4
    data["projects"]["demo"]["roles"]["verifier"]["model"] = "gpt-6.1-sol"
    with pytest.raises(ValidationError, match="different known"):
        FactoryConfig.model_validate(data)


def test_disabled_discovery_and_isolation_failure_fail_closed(autofix):
    f, sandbox, _, _, _ = autofix
    f.policy.enabled = False
    with pytest.raises(StageBlocked) as err:
        f.discover()
    assert err.value.code == "DiscoveryDisabled"
    f.policy.enabled = True
    sandbox.hook = lambda _: (_ for _ in ()).throw(StageBlocked("unavailable", "IsolationUnavailable"))
    assert f.discover()["error_code"] == "IsolationUnavailable"
    assert not f.store.findings("demo")


def test_sdk_workspace_mount_and_environment(tmp_path, monkeypatch):
    from types import SimpleNamespace

    calls = []

    class Workspace:
        def __init__(self, **kwargs):
            assert kwargs["volumes"] == [f"{tmp_path.resolve()}:/source:ro"]
            assert kwargs["forward_env"] == []
            assert kwargs["working_dir"] == SCRATCH
            assert set(os.environ) == {"PATH"}

        def execute_command(self, command, **kwargs):
            calls.append(command)
            if command.startswith("mkdir"):
                assert kwargs["cwd"] == "/workspace"
            if "def capture" in command:
                output = json.dumps({"identity": {"path": "calculator.py"}}) + "\n" + json.dumps({"stdout": "3\n"})
            else:
                output = json.dumps([["left", 1, False, None], ["right", 1, False, None]])
            return SimpleNamespace(exit_code=0, stdout=output, stderr="", timeout_occurred=False)

        def cleanup(self):
            calls.append("cleanup")

    monkeypatch.setattr("openhands.workspace.DockerWorkspace", Workspace)
    monkeypatch.setenv("PUBLISHER_SECRET", "fixture")
    sandbox = DiscoverySandbox(tmp_path, AutofixPolicy(), time.time() + 10,
                               {"PATH": os.environ["PATH"], "PUBLISHER_SECRET": "dummy"})
    assert sandbox.reproduce(PROBE, ["calculator.py"])["stdout"] == "3\n"
    assert sandbox.parameters(PROBE, ["calculator.py"]) == [["left", 1, False, None], ["right", 1, False, None]]
    assert calls[0] == f"mkdir -p {SCRATCH}"
    assert calls[-1] == "cleanup"
    assert os.environ["PUBLISHER_SECRET"] == "fixture"


def test_docker_source_is_read_only_and_probe_executes(tmp_path):
    policy = AutofixPolicy()
    if not shutil.which("docker"):
        pytest.skip("Docker CLI unavailable")
    check = subprocess.run(["docker", "image", "inspect", policy.server_image],
                           capture_output=True, timeout=5)
    if check.returncode:
        pytest.skip("local Docker daemon or Agent Server image unavailable")
    shutil.copyfile(Path(__file__).parent / "fixtures/autofix/calculator.py", tmp_path / "calculator.py")
    sandbox = DiscoverySandbox(tmp_path, policy, time.time() + 60, {"PATH": os.environ["PATH"]})
    script = (
        "from pathlib import Path\n"
        "try:\n Path('/source/changed').touch()\n"
        "except OSError as exc:\n assert exc.errno == 30\n"
        "else:\n raise AssertionError('source was writable')\n"
        f"Path('{SCRATCH}/probe').touch()\n"
    )
    with sandbox.workspace() as workspace:
        permissions = workspace.execute_command("python -B -c " + shlex.quote(script), cwd=SCRATCH, timeout=5)
        assert permissions.exit_code == 0, permissions
    result = sandbox.reproduce(PROBE, ["calculator.py"])
    assert result["exit_code"] == 0 and result["stdout"] == "3\n", result
    assert not (tmp_path / "changed").exists()
