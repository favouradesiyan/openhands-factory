"""Production discovery/delivery entry points with isolated credential-free probes."""
import json
from dataclasses import replace

import pytest

from test_delivery import delivery
from test_autofix import autofix, discover_one, ready, CANDIDATE, VERIFICATION, PROBE
from oh_factory.autofix import AutofixFactory
from oh_factory.errors import StageBlocked
from oh_factory.scm import git
from oh_factory.state import StateStore


def reopen(autofix):
    f, sandbox, scm, agents, base = autofix
    f.store.close()
    f.c.store = StateStore(f.c.config.state_db)
    return AutofixFactory(f.c, "demo", sandbox), sandbox, scm, agents, base


@pytest.mark.parametrize("case", ["reverse-import", "same-output-different-definition", "positive-import", "lambdas"])
def test_roles_replay_separately_before_definition_admission(autofix, case):
    f, sandbox, scm, _, base = autofix
    if case == "lambdas":
        (base / "calculator.py").write_text("first = lambda a,b: 3; second = lambda a,b: 3\n")
        hunter, verifier = "from calculator import first; print(first(2,2))", "from calculator import second; print(second(2,2))"
    else:
        (base / "calculator.py").write_text("def add(a,b): return 3\ndef other(a,b): return 3\ndef correct(a,b): return 4\n")
        if case == "positive-import":
            (base / "public_api.py").write_text("from calculator import add\n")
            (base / "setter.py").write_text("import public_api\nfrom calculator import other\nadd = public_api.add\npublic_api.add = other\n")
        else:
            target = "correct" if case == "reverse-import" else "other"
            (base / "public_api.py").write_text(f"from calculator import {target} as add\n")
            (base / "setter.py").write_text("import public_api\nfrom calculator import add\npublic_api.add = add\n")
        hunter, verifier = "from setter import add; print(add(2,2))", "from public_api import add; print(add(2,2))"
    git(base, "add", ".")
    git(base, "commit", "-m", "test: isolate import order")
    sandbox.candidates = [{**CANDIDATE, "reproducer": hunter}]
    sandbox.verification = {**VERIFICATION, "reproducer": verifier}
    finding = discover_one(autofix)
    assert len(sandbox.probes) == 2
    if case == "positive-import":
        assert finding["status"] == "verified"
        assert sandbox.probes[0]["identity"] == sandbox.probes[1]["identity"]
        assert f.promote(finding["fingerprint"])["issue_number"]
        assert scm.writes == 1
    else:
        assert finding["status"] == "rejected"
        assert sandbox.probes[0]["stdout"] == "3\n"
        assert sandbox.probes[1]["stdout"] == ("4\n" if case == "reverse-import" else "3\n")
        assert not finding.get("evidence") and scm.writes == 0
        assert len(finding["verification_history"][-1]["replays"]) == 2


@pytest.mark.parametrize("kind", ["timeout", "deadline", "model"])
@pytest.mark.parametrize("recover", [False, True])
def test_same_sha_retry_budget_survives_empty_hunter_and_restarts(autofix, monkeypatch, kind, recover):
    f, sandbox, scm, _, _ = autofix
    f.policy.max_verifications = f.policy.max_outstanding = 1
    original_reproduce = sandbox.reproduce
    fail = [True]
    if kind == "model":
        sandbox.models["hunter"] = f.c.config.profiles["verifier"].model
    else:
        def reproduce(self, script, paths, *, identity_only=False):
            if fail[0] and not identity_only:
                if kind == "deadline":
                    raise StageBlocked("wall-clock expired during trusted replay", "DiscoveryDeadline")
                evidence = original_reproduce(self, script, paths)
                return {**evidence, "timeout": True}
            return original_reproduce(self, script, paths, identity_only=identity_only)
        monkeypatch.setattr(sandbox, "reproduce", reproduce)
    first = f.discover()
    fingerprint, = first["findings"]
    old = f.store.finding(fingerprint)
    assert old["error_code"] == ("ModelConflict" if kind == "model" else "ProbeTimeout")
    hunter = old["hunter_proof"]
    autofix = reopen(autofix)
    f = autofix[0]
    sandbox.candidates = []
    if recover:
        fail[0] = False
        sandbox.models["verifier"] = "independent-runtime-model"
    retried = f.discover()
    assert retried["attempts"] == 1 and retried["findings"] == [fingerprint]
    finding = f.store.finding(fingerprint)
    assert finding["hunter_proof"] == hunter
    attempts = finding["verification_budgets"][old["source_sha"]]["attempts"]
    assert len(attempts) == 2 and attempts[0]["status"] == "failed"
    assert attempts[0]["job"] != attempts[1]["job"]
    if recover:
        assert finding["status"] == "verified"
        assert f.promote(fingerprint)["issue_number"] and scm.writes == 1
    else:
        assert finding["status"] == "rejected"
        again = reopen(autofix)[0]
        sandbox.candidates = [CANDIDATE]
        calls = list(sandbox.calls)
        assert again.discover()["attempts"] == 0
        assert sandbox.calls.count("verifier") == calls.count("verifier")
        assert scm.writes == 0


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("point", ["issue", "base"])
def test_post_review_auth_checkpoint_recovers_at_one_slot(autofix, monkeypatch, legacy, point):
    f, sandbox, scm, agents, base = autofix
    f.policy.max_outstanding = 1
    finding, number = ready(autofix, discover_one(autofix))
    armed = [False]
    read = scm.get_issue if point == "issue" else scm.remote_head
    def denied(*args):
        if armed[0]:
            armed[0] = False
            raise StageBlocked("access expired", "SCMAuthRequired")
        return read(*args)
    monkeypatch.setattr(scm, "get_issue" if point == "issue" else "remote_head", denied)
    agents.hooks["diff_reviewer"] = lambda _: armed.__setitem__(0, True)
    result = f.c.tick("demo")
    assert result["error_code"] == "SCMAuthRequired"
    assert result["reviewed_sha"] == result["checks"]["sha"]
    assert not result.get("publication_intent") and scm.pushes == scm.creates == 0
    agents.hooks.clear()
    if legacy:
        saved = f.store.delivery(result["job_id"])
        saved.pop("reviewed_sha")
        f.store.save_delivery(result["job_id"], saved)
        old = f.store.finding(finding["fingerprint"])
        old["hunter_proof"] = {"model": f.c.config.profiles["hunter"].model}
        with f.store.db:
            f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?", (json.dumps(old), old["fingerprint"]))
    (base / "README").write_text("base advanced without changing behavior\n")
    git(base, "commit", "-am", "docs: advance fixture base")
    f, sandbox, scm, _, _ = reopen(autofix)
    scan = f.discover()
    assert scan["max_new"] == 0 and scan["attempts"] == 1
    result = f.c.tick("demo")
    assert result["status"] == "published", (result.get("error_code"), result.get("error"))
    assert result["base_sha"] == git(base, "rev-parse", "HEAD")
    assert result["checks"]["sha"] == result["reviewed_sha"] == scm.draft.sha
    assert result["issue"] == scm.issues[number].url and scm.writes == scm.creates == scm.pushes == 1


@pytest.mark.parametrize("permit", ["recorded", "widened", "revoked"])
def test_linked_public_call_moves_only_within_recorded_and_current_scope(autofix, permit):
    f, sandbox, scm, _, base = autofix
    f.policy.max_outstanding = 1
    f.policy.allowed_paths = ["calculator.py", "public_api.py"] + (["internal.py"] if permit != "widened" else [])
    (base / "public_api.py").write_text("from calculator import add\n")
    git(base, "add", ".")
    git(base, "commit", "-m", "test: expose stable public API")
    public = "from public_api import add; print(add(2,2))"
    sandbox.candidates = [{**CANDIDATE, "reproducer": public}]
    sandbox.verification = {**VERIFICATION, "reproducer": public}
    finding, number = ready(autofix, discover_one(autofix))
    (base / "calculator.py").unlink()
    (base / "internal.py").write_text("def add(a,b): return a+b-1\n")
    (base / "public_api.py").write_text("from internal import add\n")
    git(base, "add", "-A")
    git(base, "commit", "-m", "refactor: move implementation")
    if permit == "widened":
        f.policy.allowed_paths.append("internal.py")
    elif permit == "revoked":
        f.policy.allowed_paths.remove("internal.py")
    f = reopen(autofix)[0]
    assert f.discover()["attempts"] == 1
    refreshed = f.store.finding(finding["fingerprint"])
    assert refreshed["issue_number"] == number and refreshed["issue_snapshot"] == finding["issue_snapshot"]
    if permit == "recorded":
        assert refreshed["status"] == "verified"
        assert refreshed["candidate"]["paths"] == ["internal.py"]
        assert refreshed["allowed_paths"] == finding["allowed_paths"]
    else:
        assert refreshed["status"] == "rejected" and not refreshed.get("evidence")
    assert scm.writes == 1 and scm.pushes == scm.creates == 0


def legacy_proof(f, fingerprint):
    """Persist the retained finding format, which predates replay/runtime-proof fields."""
    old = f.store.finding(fingerprint)
    old.pop("hunter_proof", None)
    old.pop("verification_budgets", None)
    for key in ("replays", "hunter_proof", "verifier_proof"):
        old["evidence"].pop(key, None)
    with f.store.db:
        f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?", (json.dumps(old), fingerprint))


@pytest.mark.parametrize("reserved", [False, True])
def test_owned_legacy_draft_reacquires_saved_base_then_repairs_same_reservation(autofix, monkeypatch, reserved):
    from oh_factory.feedback import Finding
    f, sandbox, scm, agents, base = autofix
    f.policy.max_outstanding = f.policy.max_verifications = 1
    f.p.feedback.review_bots = {"qodo[bot]": 42}
    finding, number = ready(autofix, discover_one(autofix))
    published = f.c.submit("demo", number)
    assert published["status"] == "published"
    scm.findings = [Finding(scm.draft.repo, scm.draft.number, scm.draft.sha, "pr-agent", "legacy-receipt",
                            "Document the result.", "qodo[bot]", 42, True)]
    sandbox.implementation = 'def add(left, right):\n    """Return the sum."""\n    return left + right\n'
    if reserved:
        original = f.store.start_repair
        def interrupted(*args):
            original(*args)
            raise RuntimeError("after durable reservation")
        with monkeypatch.context() as m:
            m.setattr(f.store, "start_repair", interrupted)
            blocked = f.c.tick("demo")
        assert blocked["error_code"] == "RuntimeError" and len(blocked["repairs"]) == 1
        data = f.store.delivery(blocked["job_id"])
        data.update(error_code="VerificationRequired", status="blocked")
        f.store.save_delivery(blocked["job_id"], data)
        reservation = data["repair"].copy()
    legacy_proof(f, finding["fingerprint"])
    before = list(agents.calls)
    polled = f.c.tick("demo")
    assert agents.calls == before and scm.pushes == scm.creates == 1
    (base / "README").write_text("upstream advanced; old draft keeps its source snapshot\n")
    git(base, "commit", "-am", "docs: advance unrelated base")
    autofix = reopen(autofix)
    f = autofix[0]
    reproduce = sandbox.reproduce
    fail = [True]
    def flaky(self, script, paths, *, identity_only=False):
        evidence = reproduce(self, script, paths, identity_only=identity_only)
        return {**evidence, "timeout": True} if fail[0] and not identity_only else evidence
    monkeypatch.setattr(sandbox, "reproduce", flaky)
    failed = f.discover()
    assert failed["pinned"]["sha"] == published["base_sha"] != git(base, "rev-parse", "HEAD")
    assert f.store.finding(finding["fingerprint"])["error_code"] == "ProbeTimeout"
    assert f.c.tick("demo") is None
    assert scm.pushes == scm.creates == 1
    fail[0] = False
    autofix = reopen(autofix)
    f = autofix[0]
    assert f.discover()["attempts"] == 1
    restored = f.store.finding(finding["fingerprint"])
    assert restored["source_sha"] == published["base_sha"]
    assert restored["source_hash"] == finding["source_hash"] and f._complete(restored)
    if reserved:
        monkeypatch.setattr(f.store, "start_repair", lambda *args: pytest.fail("existing reservation cannot be consumed again"))
    result = f.c.tick("demo")
    assert result["status"] == "published", (result.get("error_code"), result.get("error"))
    assert result["draft_number"] == published["draft_number"] and result["branch"] == published["branch"]
    assert result["base_sha"] == published["base_sha"]
    assert len(result["repairs"]) == 1 and result["repairs"][0]["attempt"] == 1
    if reserved:
        assert result["repairs"][0]["receipt"] == reservation["receipt"]
    assert scm.pushes == 2 and scm.creates == scm.updates == 1
    assert result["checks"]["sha"] == result["reviewed_sha"] == scm.draft.sha
    calls = list(agents.calls)
    assert f.c.tick("demo") is None
    assert agents.calls == calls and scm.pushes == 2


def test_real_github_auth_adapter_recovers_with_local_git_and_one_issue(autofix, monkeypatch, tmp_path):
    import os
    import subprocess
    from oh_factory.scm import GitHub
    f, sandbox, tracker, agents, base = autofix
    f.policy.max_outstanding = 1
    finding, number = ready(autofix, discover_one(autofix))
    issue = tracker.issues[number]
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(base), str(bare))
    git(bare, "update-ref", "refs/heads/main", git(base, "rev-parse", "HEAD"))
    gh = GitHub("owner/repo", "FIXTURE_TOKEN", env={"FIXTURE_TOKEN": "credential-fixture-only", "PATH": os.environ["PATH"]}, agent_env=f.c.agent_env)
    gh.remote = str(bare)
    actual_run = subprocess.run
    armed, drafts, pushes = [False], [], []
    def head(branch):
        result = actual_run(["git", "--git-dir", str(bare), "rev-parse", "--verify", f"refs/heads/{branch}"], text=True, capture_output=True)
        return result.stdout.strip() if result.returncode == 0 else None
    def issue_json():
        return {"number": number, "title": issue.title, "body": issue.body, "html_url": issue.url,
                "labels": [{"name": label} for label in issue.labels], "state": "open"}
    def wire(command, **kwargs):
        if command[0] != "gh":
            if command[0] == "git" and "push" in command and "refs/heads/factory/" in command[-1]:
                pushes.append(command[-1])
            return actual_run(command, **kwargs)
        path = command[4]
        if path == f"repos/owner/repo/issues/{number}":
            if armed[0]:
                armed[0] = False
                return subprocess.CompletedProcess(command, 1, "", "Bad credentials credential-fixture-only (HTTP 401)")
            output = issue_json()
        elif path.startswith("repos/owner/repo/issues?"):
            output = [[issue_json()]]
        elif "/git/matching-refs/heads/" in path:
            branch = path.split("/git/matching-refs/heads/", 1)[1]
            sha = head(branch)
            output = [{"ref": f"refs/heads/{branch}", "object": {"sha": sha}}] if sha else []
        elif path.startswith("repos/owner/repo/pulls?"):
            output = [[{**draft, "head": {**draft["head"], "sha": head(draft["head"]["ref"])}} for draft in drafts]]
        elif path == "repos/owner/repo/pulls":
            data = json.loads(kwargs["input"])
            draft = {"number": 7, "html_url": "https://github.com/owner/repo/pull/7", "state": "open", "draft": True,
                     "body": data["body"], "base": {"repo": {"full_name": "owner/repo"}, "ref": data["base"]},
                     "head": {"repo": {"full_name": "owner/repo"}, "ref": data["head"], "sha": head(data["head"])}}
            drafts.append(draft)
            output = draft
        else:
            pytest.fail(f"unexpected offline GitHub request {path}")
        return subprocess.CompletedProcess(command, 0, json.dumps(output), "")
    monkeypatch.setattr(subprocess, "run", wire)
    f.c.scms["demo"] = gh
    f = AutofixFactory(f.c, "demo", sandbox)
    agents.hooks["diff_reviewer"] = lambda _: armed.__setitem__(0, True)
    blocked = f.c.tick("demo")
    assert blocked["error_code"] == "SCMAuthRequired"
    assert blocked["reviewed_sha"] == blocked["checks"]["sha"]
    assert not drafts and not pushes and "credential-fixture-only" not in json.dumps(blocked)
    agents.hooks.clear()
    (base / "README").write_text("new base\n")
    git(base, "commit", "-am", "docs: advance offline GitHub base")
    git(base, "push", str(bare), "HEAD:refs/heads/main")
    f.store.close()
    f.c.store = StateStore(f.c.config.state_db)
    f = AutofixFactory(f.c, "demo", sandbox)
    assert f.discover()["attempts"] == 1
    result = f.c.tick("demo")
    assert result["status"] == "published", (result.get("error_code"), result.get("error"))
    assert result["issue"] == issue.url and result["draft_number"] == 7
    assert result["reviewed_sha"] == head(result["branch"]) == result["checks"]["sha"]
    assert len(pushes) == len(drafts) == 1 and tracker.writes == 1


@pytest.mark.parametrize("kind", ["timeout", "model"])
def test_alternate_isolated_import_cannot_reset_exhausted_allowance(autofix, monkeypatch, kind):
    f, sandbox, scm, _, base = autofix
    f.policy.max_verifications = f.policy.max_outstanding = 1
    (base / "calculator.py").write_text("def add(a,b): return 3\ndef other(a,b): return 3\n")
    (base / "public_api.py").write_text("from calculator import add\n")
    (base / "setter.py").write_text("import public_api\nfrom calculator import other\nadd = public_api.add\npublic_api.add = other\n")
    git(base, "add", ".")
    git(base, "commit", "-m", "test: preserve equivalent isolated import identity")
    original = "from public_api import add; print(add(2,2))"
    alternate = "from setter import add; print(add(2,2))"
    sandbox.candidates = [{**CANDIDATE, "reproducer": original}]
    sandbox.verification = {**VERIFICATION, "reproducer": original}
    if kind == "model":
        sandbox.models["hunter"] = f.c.config.profiles["verifier"].model
    else:
        reproduce = sandbox.reproduce
        def timeout(self, script, paths, *, identity_only=False):
            evidence = reproduce(self, script, paths, identity_only=identity_only)
            return evidence if identity_only else {**evidence, "timeout": True}
        monkeypatch.setattr(sandbox, "reproduce", timeout)
    fingerprint, = f.discover()["findings"]
    autofix = reopen(autofix)
    f = autofix[0]
    sandbox.candidates = []
    assert f.discover()["attempts"] == 1
    exhausted = f.store.finding(fingerprint)
    attempts = exhausted["verification_budgets"][exhausted["source_sha"]]["attempts"]
    assert len(attempts) == 2 and all(a["status"] == "failed" for a in attempts)
    autofix = reopen(autofix)
    f = autofix[0]
    sandbox.candidates = [{**CANDIDATE, "reproducer": alternate}]
    same_call = f._same_call
    comparisons = []
    def compare(*args):
        result = same_call(*args)
        comparisons.append(result)
        return result
    monkeypatch.setattr(f, "_same_call", compare)
    verifier_calls = sandbox.calls.count("verifier")
    scan = f.discover()
    finding, = f.store.findings("demo")
    assert comparisons == [False]  # The isolated-identity fallback made the match.
    assert scan["attempts"] == 0 and finding["fingerprint"] == fingerprint
    assert finding["observations"] == exhausted["observations"] + 1
    assert finding["candidate"] == exhausted["candidate"] and finding["hunter_proof"] == exhausted["hunter_proof"]
    assert finding["verification_budgets"][finding["source_sha"]]["attempts"] == attempts
    assert sandbox.calls.count("verifier") == verifier_calls and scm.writes == 0


def test_auth_checkpoint_never_adopts_matching_remote_without_intent(autofix, monkeypatch):
    f, _, scm, agents, _ = autofix
    _, number = ready(autofix, discover_one(autofix))
    read, armed = scm.get_issue, [False]
    def deny_once(number):
        if armed[0]:
            armed[0] = False
            raise StageBlocked("access expired", "SCMAuthRequired")
        return read(number)
    monkeypatch.setattr(scm, "get_issue", deny_once)
    agents.hooks["diff_reviewer"] = lambda _: armed.__setitem__(0, True)
    blocked = f.c.tick("demo")
    assert blocked["error_code"] == "SCMAuthRequired" and blocked["reviewed_sha"]
    assert not blocked.get("publication_intent")
    agents.hooks.clear()
    scm.remote = blocked["reviewed_sha"]  # Merely equal is not durable ownership evidence.
    f = reopen(autofix)[0]
    result = f.c.tick("demo")
    assert result["status"] == "blocked" and result["error_code"] == "HeadMismatch"
    assert scm.pushes == scm.creates == 0 and scm.writes == 1


def test_transport_failure_does_not_grant_auth_checkpoint_refresh(autofix, monkeypatch):
    f, _, scm, agents, _ = autofix
    _, number = ready(autofix, discover_one(autofix))
    read, armed = scm.get_issue, [False]
    def fail_once(number):
        if armed[0]:
            armed[0] = False
            raise StageBlocked("request failed", "SCMFailed")
        return read(number)
    monkeypatch.setattr(scm, "get_issue", fail_once)
    agents.hooks["diff_reviewer"] = lambda _: armed.__setitem__(0, True)
    blocked = f.c.tick("demo")
    data = f.store.delivery(blocked["job_id"])
    assert blocked["error_code"] == "SCMFailed" and blocked["reviewed_sha"]
    assert not f.delivery.can_refresh_finding(data, blocked["job_id"])
    assert scm.pushes == scm.creates == 0


@pytest.mark.parametrize("linked,retained", [(False, False), (False, True), (True, False)])
@pytest.mark.parametrize("recover", [False, True])
def test_abandoned_verifier_charges_only_its_reservation_after_reopen(autofix, linked, retained, recover):
    f, sandbox, scm, _, base = autofix
    f.policy.max_verifications = f.policy.max_outstanding = 1
    if linked:
        original, number = ready(autofix, discover_one(autofix))
        (base / "README").write_text("base advanced without changing the defect\n")
        git(base, "commit", "-am", "docs: advance fixture base")
    def crash(name):
        if name == "verifier":
            raise RuntimeError("worker stopped after durable reservation")
    sandbox.hook = staticmethod(crash)
    with pytest.raises(RuntimeError):
        f.discover()
    finding, = f.store.findings("demo")
    fingerprint, sha = finding["fingerprint"], git(base, "rev-parse", "HEAD")
    reserved = finding["verification_budgets"][sha]["attempts"][0]
    assert reserved["status"] == "reserved"
    hunter = finding["hunter_proof"]
    if retained:
        # Before this fix only the scan persisted the proven initial hunter identity.
        finding.pop("hunter_proof")
        with f.store.db:
            f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?", (json.dumps(finding), fingerprint))
    calls = sandbox.calls.count("verifier")
    sandbox.candidates = []  # Recovery cannot depend on the hunter repeating the signal.
    if recover:
        sandbox.hook = None
    for _ in range(4):
        autofix = reopen(autofix)
        f = autofix[0]
        try:
            f.discover()
        except RuntimeError:
            assert not recover
    result = f.store.finding(fingerprint)
    attempts = result["verification_budgets"][sha]["attempts"]
    assert len(attempts) == 2 and attempts[0]["job"] == reserved["job"]
    assert result["hunter_proof"] == hunter
    assert attempts[0]["status"] == "failed" and attempts[0]["error_code"] == "VerificationInterrupted"
    assert attempts[0]["configured_model"] == reserved["configured_model"]
    assert attempts[1]["job"] != attempts[0]["job"] and sandbox.calls.count("verifier") == calls + 1
    if recover:
        assert result["status"] == "verified" and result["source_sha"] == sha
        if linked:
            assert result["issue_number"] == number and scm.writes == 1
            assert f.c.tick("demo")["status"] == "published"
        else:
            assert f.promote(fingerprint)["issue_number"] and scm.writes == 1
    else:
        assert attempts[1]["status"] == "failed" and attempts[1]["error_code"] == "VerificationInterrupted"
        assert not f._can_attempt(result, sha) and scm.pushes == scm.creates == 0


def test_live_scan_owner_prevents_interrupted_reservation_recovery(autofix):
    f, sandbox, _, _, _ = autofix
    def crash(name):
        if name == "verifier":
            raise RuntimeError("worker stopped")
    sandbox.hook = staticmethod(crash)
    with pytest.raises(RuntimeError):
        f.discover()
    finding, = f.store.findings("demo")
    assert f.store.claim("autofix:demo:scan", "still-live", 60)
    assert reopen(autofix)[0].discover() is None
    assert f.c.store.finding(finding["fingerprint"]) == finding
    f.c.store.release("autofix:demo:scan", "still-live")


def test_settling_historical_reservation_preserves_newer_verified_evidence(autofix):
    f, sandbox, _, _, base = autofix
    old = discover_one(autofix)
    old_sha = old["source_sha"]
    (base / "README").write_text("newer verified snapshot\n")
    git(base, "commit", "-am", "docs: advance fixture base")
    assert f.discover()["attempts"] == 1
    current = f.store.finding(old["fingerprint"])
    assert current["status"] == "verified" and current["source_sha"] != old_sha
    # Retained legacy records can contain an unsettled older reservation.
    current["verification_budgets"][old_sha]["attempts"][0]["status"] = "reserved"
    with f.store.db:
        f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?", (json.dumps(current), current["fingerprint"]))
    sandbox.candidates = []
    calls = list(sandbox.calls)
    f = reopen(autofix)[0]
    f.discover()
    saved = f.store.finding(current["fingerprint"])
    assert saved["verification_budgets"][old_sha]["attempts"][0]["error_code"] == "VerificationInterrupted"
    for field in ("status", "source_sha", "source_hash", "candidate", "hunter_proof", "evidence", "verification"):
        assert saved[field] == current[field]
    assert sandbox.calls.count("verifier") == calls.count("verifier")
    assert f.promote(saved["fingerprint"])["issue_number"]


@pytest.mark.parametrize("failure", ["remote", "requirements", "branch"])
def test_blocked_legacy_reacquisition_keeps_other_discovery_capacity(autofix, failure):
    from pathlib import Path
    from test_autofix import SECOND_CANDIDATE, SECOND_VERIFICATION
    f, sandbox, scm, _, _ = autofix
    f.policy.max_outstanding = 3
    finding, number = ready(autofix, discover_one(autofix))
    published = f.c.submit("demo", number)
    assert published["status"] == "published"
    legacy_proof(f, finding["fingerprint"])
    if failure == "remote":
        scm.remote = "f" * 40
    elif failure == "requirements":
        scm.issues[number] = replace(scm.issues[number], body="edited requirements")
    else:
        git(Path(published["workspace"]), "switch", "-c", "other-owner")
    old_delivery = f.store.delivery(published["job_id"])
    old_finding = f.store.finding(finding["fingerprint"])
    sandbox.candidates, sandbox.verification = [SECOND_CANDIDATE], SECOND_VERIFICATION
    for _ in range(2):
        f = reopen(autofix)[0]
        scan = f.discover()
        assert scan["status"] == "completed" and not scan.get("pinned")
    findings = f.store.findings("demo")
    assert len(findings) == 2 and findings[1]["status"] == "verified"
    assert f.store.finding(finding["fingerprint"]) == old_finding
    assert f.store.delivery(published["job_id"]) == old_delivery
    assert scan["max_new"] == 1  # The blocked issue and unrelated verified finding still occupy slots.
    assert scm.writes == scm.creates == scm.pushes == 1


def test_foreign_legacy_draft_does_not_block_other_linked_refresh(autofix):
    from test_autofix import SECOND_CANDIDATE, SECOND_VERIFICATION
    f, sandbox, scm, _, base = autofix
    f.policy.max_outstanding = 3
    first, number = ready(autofix, discover_one(autofix))
    sandbox.candidates, sandbox.verification = [SECOND_CANDIDATE], SECOND_VERIFICATION
    assert f.discover()["status"] == "completed"
    second, second_number = ready(autofix, f.store.findings("demo")[1])
    assert f.c.submit("demo", number)["status"] == "published"
    legacy_proof(f, first["fingerprint"])
    scm.remote = "f" * 40
    (base / "README").write_text("base advanced\n")
    git(base, "commit", "-am", "docs: advance fixture base")
    f = reopen(autofix)[0]
    scan = f.discover()
    assert scan["status"] == "completed" and scan["refresh"] == [second["fingerprint"]]
    refreshed = f.store.finding(second["fingerprint"])
    assert refreshed["status"] == "verified" and refreshed["source_sha"] == git(base, "rev-parse", "HEAD")
    assert refreshed["issue_number"] == second_number
    assert scm.writes == 2 and scm.creates == scm.pushes == 1


def test_recovery_cannot_settle_reservation_after_losing_scan_lease(autofix, monkeypatch):
    f, sandbox, _, _, _ = autofix
    def crash(name):
        if name == "verifier":
            raise RuntimeError("worker stopped")
    sandbox.hook = staticmethod(crash)
    with pytest.raises(RuntimeError):
        f.discover()
    old, = f.store.findings("demo")
    sandbox.hook = None
    calls = list(sandbox.calls)
    save = f.store.save_finding
    def lose(data, reservation, **kwargs):
        with f.store.db:
            f.store.db.execute("UPDATE leases SET owner='other-owner' WHERE job_id=?", (reservation[0],))
        return save(data, reservation, **kwargs)
    monkeypatch.setattr(f.store, "save_finding", lose)
    with pytest.raises(StageBlocked, match="lease ownership lost"):
        f.discover()
    assert f.store.finding(old["fingerprint"]) == old and sandbox.calls == calls


def test_crash_after_verifier_completion_never_reuses_partial_evidence(autofix, monkeypatch):
    f, sandbox, _, _, _ = autofix
    f.policy.max_verifications = 1
    def crash(*args, **kwargs):
        raise RuntimeError("worker stopped before replay evidence persisted")
    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "reproduce", crash)
        with pytest.raises(RuntimeError):
            f.discover()
    old, = f.store.findings("demo")
    sha = old["source_sha"]
    job = old["verification_budgets"][sha]["attempts"][0]["job"]
    review = f.store.stages(job)[0]
    assert review.status == "completed" and not old.get("evidence")
    history = f.store.attempt_log(job, "verifier")
    sandbox.candidates = []
    for _ in range(2):
        f = reopen(autofix)[0]
        f.discover()
    current = f.store.finding(old["fingerprint"])
    assert current["status"] == "verified" and sandbox.calls.count("verifier") == 2
    assert f.store.attempt_log(job, "verifier") == history
    assert current["evidence"]["evidence_id"] != review.evidence_id
    assert len(current["verification_budgets"][sha]["attempts"]) == 2


def test_interrupted_model_conflict_retry_keeps_only_remaining_runtime_identity_retry(autofix):
    f, sandbox, scm, _, _ = autofix
    f.policy.max_verifications = 2
    configured = f.c.config.profiles["verifier"].model
    sandbox.models["hunter"] = configured
    fingerprint, = f.discover()["findings"]
    hunter = f.store.finding(fingerprint)["hunter_proof"]
    assert sandbox.calls.count("verifier") == 0
    def crash(name):
        if name == "verifier":
            raise RuntimeError("worker stopped during reserved identity retry")
    sandbox.hook = staticmethod(crash)
    sandbox.candidates = []
    f = reopen(autofix)[0]
    with pytest.raises(RuntimeError):
        f.discover()
    sandbox.hook = None
    sandbox.models["verifier"] = "independent-runtime-verifier"
    for _ in range(2):
        f = reopen(autofix)[0]
        f.discover()
    finding = f.store.finding(fingerprint)
    attempts = finding["verification_budgets"][finding["source_sha"]]["attempts"]
    assert [a.get("error_code") for a in attempts] == ["ModelConflict", "VerificationInterrupted", None]
    assert [a["status"] for a in attempts] == ["failed", "failed", "verified"]
    assert finding["status"] == "verified" and finding["hunter_proof"] == hunter
    assert finding["evidence"]["model"] == "independent-runtime-verifier"
    assert f.c.config.profiles["verifier"].model == configured and sandbox.calls.count("verifier") == 2
    assert scm.writes == 0
