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
        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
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
        monkeypatch.setattr(f.store, "start_repair", lambda *args, **kwargs: pytest.fail("existing reservation cannot be consumed again"))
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
    production_git_env = gh._git_env
    assert production_git_env()["GIT_ALLOW_PROTOCOL"] == "https"
    # Only this offline fixture substitutes a local bare transport for HTTPS.
    monkeypatch.setattr(gh, "_git_env", lambda: {**production_git_env(), "GIT_ALLOW_PROTOCOL": "file"})
    actual_run = subprocess.run
    armed, drafts, pushes = [False], [], []
    def head(branch):
        result = actual_run(["git", "--git-dir", str(bare), "rev-parse", "--verify", f"refs/heads/{branch}"], text=True, capture_output=True)
        return result.stdout.strip() if result.returncode == 0 else None
    def issue_json():
        return {"number": number, "title": issue.title, "body": issue.body, "html_url": issue.url,
                "labels": [{"name": label} for label in issue.labels], "state": "open"}
    from github_router import GitHubRouter
    from urllib.error import HTTPError
    from io import BytesIO
    router = GitHubRouter(monkeypatch)
    auth_failures = []
    label = f.c.config.projects["demo"].ready_label
    branch = f"factory/issue-{number}"
    def read_issue():
        if armed[0]:
            armed[0] = False
            auth_failures.append(True)
            raise HTTPError("https://api.github.com/", 401, "Unauthorized", {}, BytesIO(b"credential-fixture-only"))
        return issue_json()
    router.add(f"/repos/owner/repo/issues/{number}", read_issue)
    router.add("/repos/owner/repo/issues", lambda: [issue_json()],
               {"state": "open", "labels": label, "per_page": 100, "page": 1})
    for ref in (branch, "main"):
        router.add(f"/repos/owner/repo/git/matching-refs/heads/{ref}",
                   lambda ref=ref: [{"ref": f"refs/heads/{ref}", "object": {"sha": head(ref)}}] if head(ref) else [])
    router.add("/repos/owner/repo/pulls", lambda: [
        {**draft, "head": {**draft["head"], "sha": head(draft["head"]["ref"])}} for draft in drafts],
        {"state": "all", "head": f"owner:{branch}", "per_page": 100, "page": 1})
    def request(token, method, path, params=None, **kwargs):
        if method == "GET":
            return router.request(token, method, path, params, **kwargs)
        assert token == "credential-fixture-only" and method == "POST"
        assert path == "/repos/owner/repo/pulls"
        data = kwargs["body"]
        assert data["draft"] is True
        draft = {"number": 7, "html_url": "https://github.com/owner/repo/pull/7", "state": "open", "draft": True,
                 "body": data["body"], "base": {"repo": {"full_name": "owner/repo"}, "ref": data["base"]},
                 "head": {"repo": {"full_name": "owner/repo"}, "ref": data["head"], "sha": head(data["head"])}}
        drafts.append(draft)
        return draft, {}
    monkeypatch.setattr("oh_factory._vendor.github_client.github_request", request)
    def wire(command, **kwargs):
        assert command[0] != "gh", "draft publication must use the pinned transport"
        if command[0] == "git" and "push" in command and "refs/heads/factory/" in command[-1]:
            pushes.append(command[-1])
        return actual_run(command, **kwargs)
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
    assert len(auth_failures) == 1
    assert any(c[2] == "/repos/owner/repo/issues" and c[3]["labels"] == label for c in router.calls)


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
        for key in ("candidate", "allowed_paths", "hunter_proof"):
            reserved.pop(key, None)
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


@pytest.mark.parametrize("retained", [False, True], ids=["current", "legacy"])
@pytest.mark.parametrize("renewed", [False, True])
def test_reacquisition_needs_a_matching_hunter_result(autofix, renewed, retained):
    f, sandbox, scm, _, _ = autofix
    f.policy.max_verifications = 1
    original = discover_one(autofix)
    fingerprint = original["fingerprint"]
    legacy_proof(f, fingerprint)
    sandbox.candidates = []

    def interrupt_renewal(role):
        if role == "hunter" and sandbox.calls.count("hunter") == 2:
            raise RuntimeError("targeted result was never returned")

    sandbox.hook = staticmethod(interrupt_renewal)
    with pytest.raises(RuntimeError, match="targeted result"):
        f.discover()
    unrelated = original["hunter_proof"]
    assert f.store.autofix_scan("demo")["candidates"] == []
    if retained:
        finding = f.store.finding(fingerprint)
        attempt, = finding["verification_budgets"][finding["source_sha"]]["attempts"]
        for key in ("candidate", "allowed_paths", "hunter_proof"):
            attempt.pop(key, None)
        with f.store.db:
            f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?",
                               (json.dumps(finding), fingerprint))
    sandbox.hook = None

    def renew_only_in_targeted_turn(role):
        if role == "hunter":
            sandbox.candidates = [CANDIDATE] if sandbox.calls.count("hunter") == 3 and renewed else []

    sandbox.hook = staticmethod(renew_only_in_targeted_turn)
    autofix = reopen(autofix)
    autofix[0].discover()
    f = reopen(autofix)[0]
    f.discover()
    finding = f.store.finding(fingerprint)
    attempts = finding["verification_budgets"][finding["source_sha"]]["attempts"]
    assert attempts[0]["error_code"] == "VerificationInterrupted"
    assert not attempts[0].get("hunter_proof")
    if renewed:
        assert sandbox.calls.count("hunter") == 3 and sandbox.calls.count("verifier") == 2
        assert f._complete(finding) and finding["hunter_proof"] != unrelated
        assert attempts[1]["hunter_proof"] == finding["hunter_proof"]
        assert f.promote(fingerprint)["issue_number"] and scm.writes == 1
    else:
        assert sandbox.calls.count("verifier") == 1
        assert attempts[1]["error_code"] == "NotReproduced" and not finding.get("hunter_proof")
        with pytest.raises(StageBlocked, match="lacks independent reproduction"):
            f.promote(fingerprint)
        assert scm.writes == 0


@pytest.mark.parametrize("advance", [False, True], ids=["corrected-claim", "new-snapshot"])
def test_interrupted_verifier_retries_the_reserved_candidate_and_snapshot(autofix, advance):
    f, sandbox, scm, _, base = autofix
    f.policy.max_verifications = f.policy.max_outstanding = 1
    if not advance:
        sandbox.candidates = [{**CANDIDATE, "actual": "2\n"}]
    original = discover_one(autofix)
    if advance:
        (base / "calculator.py").write_text("def add(left, right):\n    return left + right - 2\n")
        git(base, "commit", "-am", "test: change observed fixture output")
        sandbox.candidates = [{**CANDIDATE, "actual": "2\n"}]
        sandbox.verification = {**VERIFICATION, "actual_stdout": "2\n"}
    else:
        sandbox.candidates = [CANDIDATE]

    def interrupt(role):
        if role == "verifier":
            raise RuntimeError("lost verifier worker")

    sandbox.hook = staticmethod(interrupt)
    with pytest.raises(RuntimeError, match="lost verifier"):
        f.discover()
    snapshot = f.store.autofix_scan("demo")
    claim, = snapshot["candidates"]
    sandbox.hook = None
    sandbox.candidates = []
    for _ in range(3):
        autofix = reopen(autofix)
        f = autofix[0]
        f.discover()
    finding = f.store.finding(original["fingerprint"])
    attempts = finding["verification_budgets"][snapshot["source_sha"]]["attempts"]
    assert [a["status"] for a in attempts] == ["failed", "verified"]
    assert attempts[0]["error_code"] == "VerificationInterrupted"
    assert attempts[0]["job"] != attempts[1]["job"]
    assert all(a["candidate"] == claim and a["input_hash"] == snapshot["source_hash"] for a in attempts)
    assert finding["candidate"] == claim and f._complete(finding)
    assert finding["evidence"]["source_sha"] == snapshot["source_sha"]
    assert finding["evidence"]["hunter_proof"] == snapshot["hunter_proof"]
    if advance:
        assert finding["verification_budgets"][original["source_sha"]] == original["verification_budgets"][original["source_sha"]]
        assert finding["evidence_history"][0]["evidence"] == original["evidence"]
    else:
        assert finding["verification_history"][0]["error_code"] == "NotReproduced"
    assert sandbox.calls.count("verifier") == 3
    assert f.promote(finding["fingerprint"])["issue_number"] and scm.writes == 1


def test_closed_finding_keeps_newer_evidence_when_historical_attempt_is_settled(autofix):
    f, sandbox, scm, _, base = autofix
    first = discover_one(autofix)
    (base / "README").write_text("New generation\n")
    git(base, "commit", "-am", "docs: update fixture source")
    f.discover()
    current, number = ready(autofix, f.store.finding(first["fingerprint"]))
    sandbox.candidates = []
    scm.issues[number] = replace(scm.issues[number], open=False)
    f.discover()
    closed = f.store.finding(first["fingerprint"])
    assert (closed["status"], closed["status_before_close"]) == ("resolved", "verified")
    historical = closed["verification_budgets"][first["source_sha"]]["attempts"][0]
    historical["status"] = "reserved"
    with f.store.db:
        f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?",
                           (json.dumps(closed), first["fingerprint"]))
    f = reopen(autofix)[0]
    f.discover()
    settled = f.store.finding(first["fingerprint"])
    assert (settled["status"], settled["status_before_close"]) == ("resolved", "verified")
    assert settled["evidence"] == current["evidence"] and settled["verification"] == current["verification"]
    settled_attempt = settled["verification_budgets"][first["source_sha"]]["attempts"][0]
    assert settled_attempt == {**historical, "status": "failed", "error_code": "VerificationInterrupted"}

    scm.issues[number] = replace(scm.issues[number], open=True)
    f.discover()
    assert f._complete(f.store.finding(first["fingerprint"]))
    assert sandbox.calls.count("verifier") == 2 and scm.writes == 1


def test_started_retry_allowance_charges_infrastructure_failures(autofix, monkeypatch):
    f, sandbox, scm, _, _ = autofix
    f.policy.max_verifications = 2
    reproduce = sandbox.reproduce

    def timeout(self, script, paths, **kwargs):
        return {**reproduce(self, script, paths, **kwargs), "timeout": True}

    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "reproduce", timeout)
        original = discover_one(autofix)
    assert original["error_code"] == "ProbeTimeout"
    sandbox.candidates = []
    errors = iter(["IsolationUnavailable", "ACPStartupTimeout"])

    def fail(role):
        if role == "verifier":
            code = next(errors, "IsolationUnavailable")
            raise StageBlocked("fixture infrastructure failure", code)

    sandbox.hook = staticmethod(fail)
    for _ in range(5):
        autofix = reopen(autofix)
        f = autofix[0]
        f.discover()
    finding = f.store.finding(original["fingerprint"])
    attempts = finding["verification_budgets"][original["source_sha"]]["attempts"]
    assert [a["error_code"] for a in attempts] == ["ProbeTimeout", "IsolationUnavailable", "ACPStartupTimeout"]
    assert attempts[0] == original["verification_budgets"][original["source_sha"]]["attempts"][0]
    assert len({a["job"] for a in attempts}) == sandbox.calls.count("verifier") == 3
    assert not f._can_attempt(finding, original["source_sha"]) and scm.writes == 0


@pytest.mark.parametrize("failure", ["definitive", "missing-checkout", "issue-read"])
def test_unavailable_saved_base_work_counts_its_slot_without_starving_discovery(autofix, monkeypatch, failure):
    from pathlib import Path
    from test_autofix import SECOND_CANDIDATE, SECOND_VERIFICATION

    f, sandbox, scm, _, _ = autofix
    f.policy.max_outstanding = 3
    first, number = ready(autofix, discover_one(autofix))
    draft = f.c.submit("demo", number)
    assert draft["status"] == "published"
    legacy_proof(f, first["fingerprint"])
    sandbox.candidates, sandbox.verification = [SECOND_CANDIDATE], SECOND_VERIFICATION
    if failure == "definitive":
        assert f.discover()["pinned"]["fingerprint"] == first["fingerprint"]
        assert f.store.finding(first["fingerprint"])["error_code"] == "NotReproduced"
    elif failure == "missing-checkout":
        workspace = Path(draft["workspace"])
        workspace.rename(workspace.with_name("archived-draft"))
    else:
        read = scm.get_issue

        def unavailable(number_to_read):
            if number_to_read == number:
                raise StageBlocked("this issue is unavailable", "SCMFailed")
            return read(number_to_read)

        monkeypatch.setattr(scm, "get_issue", unavailable)
    saved = f.store.finding(first["fingerprint"])
    f = reopen(autofix)[0]
    scan = f.discover()
    assert scan["status"] == "completed" and not scan["pinned"]
    assert scan["max_new"] == 1  # One slot for the occupied draft and one for the new result.
    second, = [x for x in f.store.findings("demo") if x["fingerprint"] != first["fingerprint"]]
    assert f._complete(second) and f.store.finding(first["fingerprint"]) == saved
    assert f.store.delivery(draft["job_id"])["reviewed_sha"] == draft["reviewed_sha"]
    assert scm.pushes == scm.creates == scm.writes == 1


def reviewed_auth_failure(autofix, monkeypatch):
    f, _, scm, agents, _ = autofix
    f.policy.max_outstanding = 1
    finding, _ = ready(autofix, discover_one(autofix))
    read = scm.get_issue

    def deny_after_review(number):
        raise StageBlocked("fixture access expired", "SCMAuthRequired")

    with monkeypatch.context() as patch:
        agents.hooks["diff_reviewer"] = lambda _: patch.setattr(scm, "get_issue", deny_after_review)
        blocked = f.c.tick("demo")
    agents.hooks.clear()
    assert scm.get_issue == read
    assert blocked["error_code"] == "SCMAuthRequired" and not blocked.get("publication_intent")
    return finding, blocked


@pytest.mark.parametrize("workspace_state", ["wrong-branch", "dirty", "different-head", "clean"])
def test_delivery_checks_the_old_checkout_before_reset(autofix, monkeypatch, workspace_state):
    from pathlib import Path

    f, _, scm, agents, base = autofix
    _, blocked = reviewed_auth_failure(autofix, monkeypatch)
    checkout = Path(blocked["workspace"])
    scratch = checkout / "operator-notes"
    if workspace_state == "wrong-branch":
        git(checkout, "switch", "-c", "operator-work")
    if workspace_state in ("wrong-branch", "dirty"):
        scratch.write_text("local draft changes\n")
    if workspace_state == "different-head":
        git(checkout, "commit", "--allow-empty", "-m", "test: unrelated local head")
    head = git(checkout, "rev-parse", "HEAD")
    branch = git(checkout, "branch", "--show-current")
    old_stages = f.store.stages(blocked["job_id"])
    old_data = f.store.delivery(blocked["job_id"])
    calls = list(agents.calls)
    (base / "README").write_text("Next upstream snapshot\n")
    git(base, "commit", "-am", "docs: update fixture base")
    f = reopen(autofix)[0]
    assert f.discover()["attempts"] == 1
    result = f.c.tick("demo")
    if workspace_state == "clean":
        assert result["status"] == "published" and scm.pushes == scm.creates == 1
        return
    assert result is None and scm.pushes == scm.creates == 0
    assert git(checkout, "rev-parse", "HEAD") == head
    assert git(checkout, "branch", "--show-current") == branch
    if workspace_state in ("wrong-branch", "dirty"):
        assert scratch.read_text() == "local draft changes\n"
    assert f.store.delivery(blocked["job_id"]) == old_data
    assert f.store.stages(blocked["job_id"]) == old_stages and agents.calls == calls


def test_delivery_rechecks_checkout_after_the_restart_transaction(autofix, monkeypatch):
    from pathlib import Path

    f, _, scm, _, base = autofix
    finding, blocked = reviewed_auth_failure(autofix, monkeypatch)
    (base / "README").write_text("Next upstream snapshot\n")
    git(base, "commit", "-am", "docs: update fixture base")
    assert f.discover()["attempts"] == 1
    save = f.store.save_delivery

    def interrupt_after_reset(job, data, **kwargs):
        save(job, data, **kwargs)
        if kwargs.get("restart_owner"):
            raise RuntimeError("interrupted before replacing checkout")

    with monkeypatch.context() as patch:
        patch.setattr(f.store, "save_delivery", interrupt_after_reset)
        with pytest.raises(RuntimeError, match="before replacing checkout"):
            f.c.submit("demo", finding["issue_number"])
    checkout = Path(blocked["workspace"])
    git(checkout, "switch", "-c", "work-after-interruption")
    notes = checkout / "notes"
    notes.write_text("new local work\n")
    f = reopen(autofix)[0]
    transition = f.store.delivery(blocked["job_id"])
    assert transition["restart_checkout_sha"] == blocked["reviewed_sha"]
    with pytest.raises(StageBlocked) as exc:
        f.c.submit("demo", finding["issue_number"])
    assert exc.value.code == "HeadMismatch"
    assert f.store.delivery(blocked["job_id"]) == transition
    assert notes.read_text() == "new local work\n"
    assert git(checkout, "branch", "--show-current") == "work-after-interruption"
    assert scm.pushes == scm.creates == 0


@pytest.mark.parametrize("foreign_tip", [False, True])
def test_auth_publication_ownership_survives_another_stale_restart(autofix, monkeypatch, foreign_tip):
    f, _, scm, agents, base = autofix
    _, blocked = reviewed_auth_failure(autofix, monkeypatch)

    def advance(text):
        (base / "README").write_text(text)
        git(base, "commit", "-am", "docs: advance fixture upstream")

    advance("First refresh\n")
    assert f.discover()["attempts"] == 1
    agents.hooks["diff_reviewer"] = lambda _: advance("Second refresh during review\n")
    stale = f.c.tick("demo")
    assert stale["error_code"] == "StaleVerification" and stale["auth_recovery"]
    assert not stale.get("publication_intent") and scm.pushes == scm.creates == 0
    agents.hooks.clear()
    f = reopen(autofix)[0]
    assert f.discover()["attempts"] == 1
    if foreign_tip:
        agents.hooks["diff_reviewer"] = lambda workspace: setattr(scm, "remote", git(workspace, "rev-parse", "HEAD"))
    result = f.c.tick("demo")
    assert result["job_id"] == blocked["job_id"]
    if foreign_tip:
        assert result["error_code"] == "HeadMismatch" and result["auth_recovery"]
        assert scm.remote == result["reviewed_sha"] and not result.get("publication_intent")
        assert scm.pushes == scm.creates == 0
    else:
        assert result["status"] == "published"
        assert scm.pushes == scm.creates == 1 and scm.remote == result["reviewed_sha"]


def test_tick_verifies_all_still_trusted_receipts_observed_during_legacy_poll(autofix):
    from oh_factory.feedback import Finding

    f, _, scm, agents, _ = autofix
    first, number = ready(autofix, discover_one(autofix))
    published = f.c.submit("demo", number)
    assert published["status"] == "published"
    legacy_proof(f, first["fingerprint"])
    f.p.feedback.review_bots = {"review-service": 9}
    receipts = [Finding(scm.draft.repo, scm.draft.number, scm.draft.sha, "pr-agent", str(i),
                        f"Fixture feedback {i}", "review-service", 9, True) for i in range(3)]
    scm.findings = receipts
    observed = f.c.tick("demo")
    assert observed["feedback_pending"] == receipts[0].key
    assert {record["status"] for record in observed["feedback_receipts"].values()} == {"verifying"}
    assert f.discover()["attempts"] == 1
    f = reopen(autofix)[0]
    agents.replies["diff_reviewer"] = "VERDICT: REJECT"
    scm.findings = receipts[:2]
    job = published["job_id"]
    for receipt in receipts[:2]:
        result = f.c.tick("demo")
        assert result["feedback_receipts"][receipt.key]["status"] == "ignored"
        row, = f.store.stages(f"{job}:feedback:{receipt.key}")
        assert row.status == "completed" and row.input_sha == published["reviewed_sha"]
    assert f.c.tick("demo") is None
    assert not f.store.stages(f"{job}:feedback:{receipts[2].key}")
    assert not result.get("repairs") and scm.pushes == scm.creates == scm.writes == 1


@pytest.mark.parametrize("alternate_result", [3, 4])
def test_deduplicated_rediscovery_replays_the_harness_that_earned_the_proof(autofix, alternate_result):
    f, sandbox, scm, _, base = autofix
    original_script = "from interface import add; print(add(2, 2))"
    alternate_script = "from redirect import selected; print(selected(2, 2))"
    (base / "interface.py").write_text("from calculator import add\n")
    git(base, "add", "interface.py")
    git(base, "commit", "-m", "test: expose addition through an interface")
    sandbox.candidates = [{**CANDIDATE, "reproducer": original_script}]
    sandbox.verification = {**VERIFICATION, "reproducer": original_script}
    original = discover_one(autofix)

    with (base / "calculator.py").open("a") as source:
        source.write("\ndef fixed(left, right): return left + right\n")
    selected = "add" if alternate_result == 3 else "fixed"
    (base / "redirect.py").write_text(
        f"import interface\nfrom calculator import {selected} as selected\ninterface.add = selected\n"
    )
    git(base, "add", ".")
    git(base, "commit", "-m", "test: expose an alternate import")
    sandbox.candidates = [{**CANDIDATE, "reproducer": alternate_script}]
    sandbox.models.update(hunter="fresh-hunter", verifier=original["hunter_proof"]["model"])
    scan = f.discover()
    f = reopen(autofix)[0]
    row, = f.store.findings("demo")
    assert row["fingerprint"] == original["fingerprint"]
    assert row["candidate"]["reproducer"] == original_script
    assert row["evidence_history"][-1]["evidence"] == original["evidence"]
    if alternate_result == 3:
        assert f._complete(row)
        attempt, = row["verification_budgets"][scan["source_sha"]]["attempts"]
        assert row["evidence"]["model"] == original["hunter_proof"]["model"]
        assert row["hunter_proof"] == scan["hunter_proof"]
        assert row["evidence"]["hunter_claim"]["candidate"]["reproducer"] == alternate_script
        assert attempt["replays"]["saved_call"]["identity"] == attempt["replays"]["hunter"]["identity"]
        assert f.promote(row["fingerprint"])["issue_number"] and scm.writes == 1
    else:
        attempt = row["verification_history"][-1]
        assert attempt["error_code"] == "NotReproduced"
        assert attempt["replays"]["hunter"]["stdout"] == "4\n"
        assert attempt["replays"]["verifier"]["stdout"] == "3\n"
        with pytest.raises(StageBlocked) as blocked:
            f.promote(row["fingerprint"])
        assert blocked.value.code == "VerificationRequired" and scm.writes == 0


@pytest.mark.parametrize("targeted_actual", ["3\n", "8\n"])
def test_targeted_producer_must_agree_on_the_pinned_snapshot(autofix, targeted_actual):
    f, sandbox, scm, _, _ = autofix
    original, number = ready(autofix, discover_one(autofix))
    draft = f.c.submit("demo", number)
    legacy_proof(f, original["fingerprint"])
    f, *_ = autofix = reopen(autofix)
    calls = sandbox.calls.count("verifier")
    sandbox.candidates = [{**CANDIDATE, "actual": targeted_actual}]
    scan = f.discover()
    f = reopen(autofix)[0]
    row = f.store.finding(original["fingerprint"])
    assert scan["pinned"]["sha"] == draft["base_sha"] == row["source_sha"]
    assert sandbox.calls.count("verifier") == calls + 1 and scm.pushes == 1
    if targeted_actual == "3\n":
        assert f._complete(row) and row["evidence"]["hunter_claim"]["source_sha"] == draft["base_sha"]
    else:
        assert not f._complete(row) and row["error_code"] == "NotReproduced"
        assert row["verification_history"][-1]["hunter_claim"]["candidate"]["actual"] == targeted_actual


@pytest.fixture
def retained_discovery(autofix):
    import subprocess
    from types import ModuleType

    retained = ModuleType("oh_factory.retained_autofix")
    retained.__package__ = "oh_factory"
    source = subprocess.run(["git", "show", "2833f338:src/oh_factory/autofix.py"], capture_output=True)
    if source.returncode:
        pytest.skip("2833f338 Git object is required to write retained SQLite fixtures")
    # Adapt only the old runner's ownership arguments to the current StateStore API.
    code = source.stdout.decode()
    code = code.replace("def _seed(self, job, task, role):", "def _seed(self, job, task, role, lease):")
    code = code.replace("self._seed(job, prompt, role)", "self._seed(job, prompt, role, lease)")
    code = code.replace("self.c.config.profiles[a.profile].model}])",
                        "self.c.config.profiles[a.profile].model}], lease=lease)")
    code = code.replace('self.store.bind_input(job, role, scan["source_hash"])',
                        'self.store.bind_input(job, role, scan["source_hash"], lease=lease)')
    code = code.replace("self.store.block(job, role, exc.code, str(exc))",
                        "self.store.block(job, role, exc.code, str(exc), lease=lease)")
    exec(compile(code, "2833f338:autofix.py", "exec"), vars(retained))
    f, sandbox, *_ = autofix
    return retained.AutofixFactory(f.c, "demo", sandbox)


def advance_fixture_base(base):
    (base / "README").write_text("An unrelated change to the base.\n")
    git(base, "commit", "-am", "docs: change the fixture base")


@pytest.mark.parametrize("upgrade_case", ["new-base", "corrected", "missing-scan"])
def test_upgrade_from_retained_sqlite_resumes_the_verifier_input(autofix, retained_discovery, upgrade_case):
    f, sandbox, scm, _, base = autofix
    f.policy.max_verifications = 1
    if upgrade_case != "new-base":
        f.policy.allowed_paths = ["calculator.py", "README"]
        sandbox.candidates = [{**CANDIDATE, "actual": "2\n", "paths": ["README"]}]
    retained_discovery.discover()
    original, = f.store.findings("demo")
    if upgrade_case == "new-base":
        advance_fixture_base(base)
    f.policy.allowed_paths = ["calculator.py"]
    sandbox.candidates = [CANDIDATE]

    def disconnect(role):
        if role == "verifier":
            raise EOFError("verifier worker disconnected")

    sandbox.hook = staticmethod(disconnect)
    with pytest.raises(EOFError):
        retained_discovery.discover()
    scan = f.store.autofix_scan("demo")
    sha = scan["source_sha"]
    reservation, = f.store.finding(original["fingerprint"])["verification_budgets"][sha]["attempts"]
    assert reservation["status"] == "reserved" and "candidate" not in reservation
    if upgrade_case == "missing-scan":
        with f.store.db:
            f.store.db.execute("DELETE FROM autofix_scans WHERE project='demo'")
    sandbox.hook = None
    sandbox.candidates = []
    before = sandbox.calls.count("verifier")
    for _ in range(2):
        f, *_ = autofix = reopen(autofix)
        f.discover()
    row = f.store.finding(original["fingerprint"])
    budget = row["verification_budgets"][sha]
    assert budget["limit"] == 1
    assert budget["attempts"][0]["error_code"] == "VerificationInterrupted"
    if upgrade_case == "missing-scan":
        assert sandbox.calls.count("verifier") == before
        assert not f._can_attempt(row, sha)
        with pytest.raises(StageBlocked, match="Restore a matching SQLite backup"):
            f.promote(row["fingerprint"])
        assert scm.writes == 0
        return
    failed, retried = budget["attempts"]
    assert failed["job"] == reservation["job"] != retried["job"]
    assert failed["candidate"] == retried["candidate"] == CANDIDATE
    assert failed["input_hash"] == retried["input_hash"] == scan["source_hash"]
    assert failed["allowed_paths"] == retried["allowed_paths"] == ["calculator.py"]
    assert row["evidence"]["hunter_proof"] == scan["hunter_proof"]
    assert row["source_sha"] == sha and f._complete(row)
    assert sandbox.calls.count("verifier") == before + 1
    assert f.promote(row["fingerprint"])["issue_number"] and scm.writes == 1


@pytest.mark.parametrize("remaining", [0, 1])
def test_upgrade_counts_distinct_retained_verifier_dispatches_after_allowance_started(
    autofix, retained_discovery, monkeypatch, remaining
):
    f, sandbox, scm, _, _ = autofix
    f.policy.max_verifications = 2 + remaining
    sandbox.candidates = [{**CANDIDATE, "actual": "2\n"}]
    retained_discovery.discover()
    sandbox.candidates = [CANDIDATE]
    reproduce = sandbox.reproduce
    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "reproduce", lambda *args, **kw: {**reproduce(*args, **kw), "timeout": True})
        retained_discovery.discover()

    def unavailable(role):
        if role == "verifier":
            raise StageBlocked("fixture verifier unavailable", "IsolationUnavailable")

    sandbox.hook = staticmethod(unavailable)
    retained_discovery.discover()
    retained_discovery.discover()
    old, = f.store.findings("demo")
    attempts = old["verification_budgets"][old["source_sha"]]["attempts"]
    assert len(attempts) < 3 and sandbox.calls.count("verifier") == 4
    history = old["verification_history"]
    assert history[0]["error_code"] == "NotReproduced"
    history.append(dict(history[-1]))
    with f.store.db:
        f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?",
                           (json.dumps(old), old["fingerprint"]))
    sandbox.hook = None
    for _ in range(3):
        f, *_ = autofix = reopen(autofix)
        f.discover()
    row = f.store.finding(old["fingerprint"])
    assert sandbox.calls.count("verifier") == 4 + remaining
    assert row["verification_history"] == history
    assert f._complete(row) == bool(remaining)
    assert not f._can_attempt(row, old["source_sha"]) and scm.writes == 0


def test_pinned_outage_yields_one_scan_and_keeps_the_drafts_slot(autofix):
    from test_autofix import SECOND_CANDIDATE, SECOND_VERIFICATION

    f, sandbox, scm, _, base = autofix
    f.policy.max_outstanding = 3
    original, number = ready(autofix, discover_one(autofix))
    draft = f.c.submit("demo", number)
    legacy_proof(f, original["fingerprint"])
    advance_fixture_base(base)
    sandbox.candidates = [SECOND_CANDIDATE]
    sandbox.verification = SECOND_VERIFICATION

    def pinned_unavailable(role):
        if role == "hunter" and f.store.autofix_scan("demo")["pinned"]:
            raise StageBlocked("saved-base sandbox unavailable", "IsolationUnavailable")

    sandbox.hook = staticmethod(pinned_unavailable)
    scans = []
    for _ in range(3):
        f, *_ = autofix = reopen(autofix)
        scans.append(f.discover())
    assert [bool(scan["pinned"]) for scan in scans] == [True, False, True]
    assert scans[1]["max_new"] == 1
    second, = [row for row in f.store.findings("demo") if row["fingerprint"] != original["fingerprint"]]
    assert f._complete(second) and second["source_sha"] == git(base, "rev-parse", "HEAD")
    legacy = f.store.finding(original["fingerprint"])
    assert not legacy["verification_budgets"][draft["base_sha"]]["attempts"]
    assert f.store.delivery(draft["job_id"])["reviewed_sha"] == draft["reviewed_sha"]
    assert scm.writes == scm.pushes == scm.creates == 1


def bot_receipt(f, scm, identity):
    from oh_factory.feedback import Finding

    f.p.feedback.review_bots = {"automated-review": 401}
    return Finding(scm.draft.repo, scm.draft.number, scm.draft.sha, "pr-agent", identity,
                   "Improve the function documentation.", "automated-review", 401, True)


@pytest.mark.parametrize("boundary", ["feedback", "adoption"])
def test_saved_base_writes_check_the_owner_after_scm_reads(autofix, monkeypatch, boundary):
    from oh_factory.delivery import Delivery

    f, sandbox, scm, _, _ = autofix
    original, number = ready(autofix, discover_one(autofix))
    draft = f.c.submit("demo", number)
    legacy_proof(f, original["fingerprint"])
    scm.findings = [bot_receipt(f, scm, "observed-during-expiry")]

    def expire():
        with f.store.db:
            f.store.db.execute("UPDATE leases SET expires=0 WHERE job_id=?", (draft["job_id"],))

    if boundary == "adoption":
        assert f.discover()["attempts"] == 1
        can_reacquire = Delivery.can_reacquire

        def expire_on_adoption(self, *args):
            result = can_reacquire(self, *args)
            expire()
            return result

        monkeypatch.setattr(Delivery, "can_reacquire", expire_on_adoption)
    else:
        feedback = scm.feedback

        def expire_on_feedback(*args):
            snapshot = feedback(*args)
            expire()
            return snapshot

        monkeypatch.setattr(scm, "feedback", expire_on_feedback)
    before = f.store.delivery(draft["job_id"])
    with pytest.raises(StageBlocked) as lost:
        f.c.submit("demo", number)
    assert lost.value.code == "LeaseLost"
    f = reopen(autofix)[0]
    assert f.store.delivery(draft["job_id"]) == before
    assert scm.pushes == scm.creates == 1


@pytest.mark.parametrize("interrupt_at", ["clone", "parking", "installation"])
def test_replacement_checkout_preserves_local_files_through_restart(autofix, monkeypatch, interrupt_at):
    from pathlib import Path

    f, _, scm, _, base = autofix
    _, blocked = reviewed_auth_failure(autofix, monkeypatch)
    old = Path(blocked["workspace"])
    with (old / ".git" / "info" / "exclude").open("a") as excludes:
        excludes.write("\nnotes.txt\n")
    note = "This private note is outside the issue scope.\n"
    (old / "notes.txt").write_text(note)
    advance_fixture_base(base)
    assert f.discover()["attempts"] == 1
    checkout, rename = scm.checkout, Path.rename
    with monkeypatch.context() as patch:
        def clone(*args):
            checkout(*args)
            raise KeyboardInterrupt

        def move(source, target):
            result = rename(source, target)
            if ((interrupt_at == "parking" and source == old)
                    or (interrupt_at == "installation" and target == old)):
                raise KeyboardInterrupt
            return result

        if interrupt_at == "clone":
            patch.setattr(scm, "checkout", clone)
        else:
            patch.setattr(Path, "rename", move)
        with pytest.raises(KeyboardInterrupt):
            f.c.tick("demo")
    f = reopen(autofix)[0]
    checkpoint = f.store.delivery(blocked["job_id"])
    assert "base_sha" not in checkpoint
    assert bool(checkpoint.get("checkout_install")) == (interrupt_at != "clone")
    assert scm.pushes == scm.creates == 0
    if interrupt_at == "installation":
        assert git(old, "rev-parse", "HEAD") == git(base, "rev-parse", "HEAD")
        monkeypatch.setattr(scm, "checkout", lambda *args: pytest.fail("replacement is already installed"))
    result = f.c.tick("demo")
    assert result["status"] == "published" and result["base_sha"] == git(base, "rev-parse", "HEAD")
    backup, = map(Path, result["previous_checkouts"])
    assert (backup / "notes.txt").read_text() == note
    assert git(backup, "rev-parse", "HEAD") == blocked["reviewed_sha"]
    assert result["checks"]["sha"] == result["reviewed_sha"] == scm.draft.sha
    assert scm.pushes == scm.creates == 1


@pytest.mark.parametrize("interruption", [EOFError, OSError])
def test_reserved_repair_precedes_queued_receipts_and_resumes_after_interruptions(autofix, monkeypatch, interruption):
    f, sandbox, scm, agents, _ = autofix
    original, number = ready(autofix, discover_one(autofix))
    draft = f.c.submit("demo", number)
    first = bot_receipt(f, scm, "first-review")
    scm.findings = [first]
    start = f.store.start_repair

    def disconnect(*args, **kwargs):
        start(*args, **kwargs)
        raise interruption("lost the worker after saving its reservation")

    with monkeypatch.context() as patch:
        patch.setattr(f.store, "start_repair", disconnect)
        blocked = f.c.tick("demo")
    assert blocked["error_code"] == interruption.__name__
    attempt = blocked["repair"]["attempt"]
    sandbox.implementation = 'def add(left, right):\n    """Return the sum."""\n    return left + right\n'
    second = bot_receipt(f, scm, "second-review")
    if interruption is EOFError:
        legacy_proof(f, original["fingerprint"])
        scm.findings.append(second)
        polled = f.c.submit("demo", number)
        assert polled["feedback_receipts"][second.key]["status"] == "verifying"
        assert not polled.get("feedback_pending") and "checks" not in polled
        saved = f.store.delivery(draft["job_id"])
        saved["feedback_pending"] = second.key  # The old poller could leave this selected on disk.
        f.store.save_delivery(draft["job_id"], saved)
        assert f.discover()["attempts"] == 1

    f = reopen(autofix)[0]
    monkeypatch.setattr(f.store, "start_repair", lambda *args, **kwargs: pytest.fail("the receipt is already reserved"))
    fixed = f.c.tick("demo")
    assert fixed["status"] == "published" and fixed["draft_number"] == draft["draft_number"]
    reserved, = fixed["repairs"]
    assert reserved["attempt"] == attempt and reserved["receipt"] == first.key
    assert reserved["resume_attempts"] == 1
    assert fixed["feedback_receipts"][first.key]["status"] == "repaired"
    assert fixed["checks"]["sha"] == fixed["reviewed_sha"] == scm.draft.sha
    assert scm.pushes == 2 and scm.creates == 1
    if interruption is EOFError:
        assert fixed["feedback_receipts"][second.key]["status"] == "obsolete"
        assert not f.store.stages(f"{draft['job_id']}:feedback:{second.key}")
        current = bot_receipt(f, scm, "replacement-review")
        scm.findings.append(current)
        agents.replies["diff_reviewer"] = "VERDICT: REJECT"
        observed = f.c.tick("demo")
        assert observed["feedback_receipts"][current.key]["status"] == "ignored"
        row, = f.store.stages(f"{draft['job_id']}:feedback:{current.key}")
        assert row.input_sha == scm.draft.sha
    f.c.tick("demo")  # Allow the first CI observation for the replacement head.
    assert f.c.tick("demo") is None and scm.pushes == 2


def test_upgrade_recovers_completed_targeted_hunter_from_the_reserved_job(autofix, retained_discovery):
    f, sandbox, _, _, _ = autofix
    f.policy.max_verifications = f.policy.max_outstanding = 1
    original, number = ready(autofix, discover_one(autofix))
    draft = f.c.submit("demo", number)
    legacy_proof(f, original["fingerprint"])

    def disconnect(role):
        if role == "verifier":
            raise EOFError("verifier stopped after targeted discovery")

    sandbox.hook = staticmethod(disconnect)
    with pytest.raises(EOFError):
        retained_discovery.discover()
    row = f.store.finding(original["fingerprint"])
    reserved, = row["verification_budgets"][draft["base_sha"]]["attempts"]
    targeted, = f.store.stages(reserved["job"] + ":hunter")
    assert targeted.status == "completed" and reserved["status"] == "reserved"

    sandbox.hook = None
    sandbox.candidates = []
    hunters = sandbox.calls.count("hunter")
    for _ in range(2):
        f, *_ = autofix = reopen(autofix)
        f.discover()
    restored = f.store.finding(original["fingerprint"])
    assert f._complete(restored)
    assert restored["hunter_proof"]["conversation_id"] == targeted.conversation_id
    assert sandbox.calls.count("hunter") == hunters
    assert restored["source_sha"] == draft["base_sha"]


@pytest.mark.parametrize("producer_actual", ["3\n", "9\n"])
def test_retained_completed_pinned_evidence_requires_the_producers_agreement(
    autofix, retained_discovery, producer_actual
):
    f, sandbox, _, _, _ = autofix
    original, number = ready(autofix, discover_one(autofix))
    draft = f.c.submit("demo", number)
    legacy_proof(f, original["fingerprint"])
    sandbox.candidates = [{**CANDIDATE, "actual": producer_actual}]
    retained_discovery.discover()
    f = reopen(autofix)[0]
    row = f.store.finding(original["fingerprint"])
    assert row["source_sha"] == draft["base_sha"]
    assert row["evidence"]["stdout"] == "3\n" and "hunter_claim" not in row["evidence"]
    assert f._complete(row) == (producer_actual == "3\n")


def erase_current_claims(f, fingerprint, *, producer_changes):
    """Emulate persisted evidence before claims were bound to producing responses."""
    row = f.store.finding(fingerprint)
    row.pop("hunter_claim", None)
    row["evidence"].pop("hunter_claim", None)
    producer = f.store.completed_hunters("demo", row["hunter_proof"]["conversation_id"])[0]
    claims = json.loads(producer["output"])
    claims[0].update(producer_changes)
    with f.store.db:
        f.store.db.execute("UPDATE stages SET output=? WHERE job_id=? AND stage='hunter'",
                           (json.dumps(claims), producer["job_id"]))
        f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?",
                           (json.dumps(row), fingerprint))
    return row


def test_rejected_legacy_claim_cannot_be_invented_from_the_saved_candidate(autofix):
    f, sandbox, scm, _, _ = autofix
    finding = discover_one(autofix)
    erase_current_claims(f, finding["fingerprint"], producer_changes={"actual": "9\n"})
    assert not f._complete(f.store.finding(finding["fingerprint"]))
    sandbox.candidates = []
    f = reopen(autofix)[0]
    f.discover()
    row = f.store.finding(finding["fingerprint"])
    assert not f._complete(row) and not row.get("evidence")
    assert row["error_code"] == "NotReproduced" and scm.writes == 0
    with pytest.raises(StageBlocked):
        f.promote(row["fingerprint"])


def test_same_snapshot_legacy_producer_must_name_the_observed_implementation(autofix):
    f, _, scm, _, _ = autofix
    finding, number = ready(autofix, discover_one(autofix))
    old = f.c.submit("demo", number)
    erase_current_claims(f, finding["fingerprint"], producer_changes={"paths": ["README"]})
    f = reopen(autofix)[0]
    assert not f._complete(f.store.finding(finding["fingerprint"]))
    result = f.c.submit("demo", number)
    assert result["error_code"] == "VerificationRequired"
    assert scm.pushes == scm.creates == 1
    assert f.store.delivery(old["job_id"])["autofix_evidence_id"] == old["autofix_evidence_id"]


@pytest.mark.parametrize("write", ["push", "draft"])
def test_final_admission_read_cannot_outlive_the_publication_owner(autofix, monkeypatch, write):
    f, _, scm, _, _ = autofix
    _, number = ready(autofix, discover_one(autofix))
    head = scm.remote_head
    def lose_after_admission(branch):
        sha = head(branch)
        run = f.store.db.execute("SELECT current_stage FROM runs WHERE job_id=?", (f"demo:issue-{number}",)).fetchone()
        if branch == "main" and run and run[0] == "publication":
            if scm.pushes == (0 if write == "push" else 1):
                with f.store.db:
                    f.store.db.execute("UPDATE leases SET expires=0 WHERE job_id=?", (f"demo:issue-{number}",))
        return sha

    monkeypatch.setattr(scm, "remote_head", lose_after_admission)
    with pytest.raises(StageBlocked) as lost:
        f.c.submit("demo", number)
    assert lost.value.code == "LeaseLost"
    assert scm.pushes == (0 if write == "push" else 1) and scm.creates == 0
    if write == "push":
        assert not f.store.delivery(f"demo:issue-{number}").get("publication_intent")


def test_targeted_hunter_dispatches_count_toward_retained_allowance(autofix):
    f, sandbox, scm, _, _ = autofix
    row = discover_one(autofix)
    sha = row["source_sha"]
    first, = row["verification_budgets"][sha]["attempts"]
    first.update(status="failed", error_code="ModelConflict")
    row["verification_budgets"][sha]["limit"] = 2
    row.update(status="rejected", error_code="ModelConflict")
    row.pop("evidence")
    row.pop("verification")
    history = row.setdefault("verification_history", [])
    for index in range(2):
        reservation = {**first, "job": f"autofix:demo:old-{index}:verifier",
                       "error_code": "IsolationUnavailable"}
        hunter = reservation["job"] + ":hunter"
        f._seed(hunter, "Retained targeted discovery", "hunter")
        f.store.start_attempt(hunter, "hunter")
        f.store.block(hunter, "hunter", "IsolationUnavailable", "sandbox unavailable")
        history.append(reservation)
    history.append(dict(history[-1]))  # A duplicate history row is one dispatch.
    with f.store.db:
        f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?",
                           (json.dumps(row), row["fingerprint"]))
    calls = list(sandbox.calls)
    f = reopen(autofix)[0]
    f.discover()
    after = f.store.finding(row["fingerprint"])
    budget = after["verification_budgets"][sha]
    assert budget["retained_charges"] == 2 and not f._can_attempt(after, sha)
    assert after["verification_history"] == history and scm.writes == 0
    assert sandbox.calls.count("verifier") == calls.count("verifier")


def test_full_pool_yields_a_failed_pinned_draft_to_another_linked_refresh(autofix):
    from test_autofix import SECOND_CANDIDATE, SECOND_VERIFICATION

    f, sandbox, _, _, base = autofix
    f.policy.max_outstanding = 3
    first, number = ready(autofix, discover_one(autofix))
    sandbox.candidates, sandbox.verification = [SECOND_CANDIDATE], SECOND_VERIFICATION
    f.discover()
    second, _ = ready(autofix, f.store.findings("demo")[1])
    f.c.submit("demo", number)
    legacy_proof(f, first["fingerprint"])
    f.policy.max_outstanding = 2
    advance_fixture_base(base)

    def unavailable(role):
        if role == "hunter":
            raise StageBlocked("only saved-base hunter is unavailable", "IsolationUnavailable")

    sandbox.hook = staticmethod(unavailable)
    assert f.discover()["pinned"]["fingerprint"] == first["fingerprint"]
    f = reopen(autofix)[0]
    scan = f.discover()
    assert not scan["pinned"] and scan["max_new"] == 0
    assert scan["refresh"] == [second["fingerprint"]]
    updated = f.store.finding(second["fingerprint"])
    assert f._complete(updated) and updated["source_sha"] == git(base, "rev-parse", "HEAD")


def test_reserved_verifier_can_resume_without_calling_a_general_hunter(autofix):
    f, sandbox, _, _, _ = autofix
    f.policy.max_verifications = f.policy.max_outstanding = 1

    def disconnect(role):
        if role == "verifier":
            raise EOFError("verifier disconnected")

    sandbox.hook = staticmethod(disconnect)
    with pytest.raises(EOFError):
        f.discover()
    row, = f.store.findings("demo")
    hunters = sandbox.calls.count("hunter")

    def unavailable(role):
        if role == "hunter":
            raise StageBlocked("general hunter is down", "IsolationUnavailable")

    sandbox.hook = staticmethod(unavailable)
    f = reopen(autofix)[0]
    f.discover()  # Settle the interrupted scan without another model dispatch.
    scan = f.discover()
    assert scan["status"] == "completed" and scan["saved_retries"] == [row["fingerprint"]]
    assert f._complete(f.store.finding(row["fingerprint"]))
    assert sandbox.calls.count("hunter") == hunters


@pytest.mark.parametrize("failures", [1, 2])
def test_failed_checkout_install_refreshes_its_existing_slot_after_another_base_change(autofix, monkeypatch, failures):
    from pathlib import Path

    f, _, scm, _, base = autofix
    _, blocked = reviewed_auth_failure(autofix, monkeypatch)
    checkout = Path(blocked["workspace"])
    advance_fixture_base(base)
    f.discover()
    rename = Path.rename

    def temporary_failure(source, target):
        if source.name.startswith(checkout.name + "-checkout-") and target == checkout:
            raise OSError("temporary directory rename failure")
        return rename(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", temporary_failure)
        failed = f.c.tick("demo")
        if failures == 2:
            job_id = failed["job_id"]
            first_finish = f.store.db.execute(
                "SELECT finished_at FROM runs WHERE job_id=?", (job_id,)
            ).fetchone()[0]
            issues = list(scm.eligible_issues(f.c.config.projects["demo"].ready_label))
            continued = []

            def remaining_issues(label):
                yield from issues
                continued.append(True)

            patch.setattr(scm, "eligible_issues", remaining_issues)
            assert f.c.tick("demo") is None
            assert continued == [True]
            saved = f.store.delivery(job_id)
            assert saved["error_code"] == saved["interrupted_error"] == "OSError"
            assert saved["checkout_install"] == failed["checkout_install"]
            run = f.store.db.execute(
                "SELECT status,error_code,finished_at FROM runs WHERE job_id=?", (job_id,)
            ).fetchone()
            assert tuple(run[:2]) == ("blocked", "OSError")
            assert run[2] > first_finish
    assert failed["error_code"] == "OSError" and failed["checkout_install"]
    intermediate = failed["checkout_install"]["sha"]
    (base / "README").write_text("upstream advanced again while installation was interrupted\n")
    git(base, "commit", "-am", "docs: advance interrupted fixture")
    f = reopen(autofix)[0]
    scan = f.discover()
    assert scan["attempts"] == 1 and scan["max_new"] == 0
    result = f.c.tick("demo")
    assert result["status"] == "published" and result["base_sha"] == git(base, "rev-parse", "HEAD")
    assert result["base_sha"] != intermediate and scm.pushes == scm.creates == 1
    assert not result.get("checkout_install")
    assert all(Path(path).is_dir() for path in result["previous_checkouts"])


@pytest.mark.parametrize("changed", [False, True])
def test_upgrade_recognizes_an_installed_replacement_without_erasing_local_work(autofix, monkeypatch, changed):
    from pathlib import Path

    f, _, scm, _, base = autofix
    _, blocked = reviewed_auth_failure(autofix, monkeypatch)
    checkout = Path(blocked["workspace"])
    advance_fixture_base(base)
    f.discover()
    rename = Path.rename

    def stop_after_install(source, target):
        result = rename(source, target)
        if target == checkout:
            raise KeyboardInterrupt
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", stop_after_install)
        with pytest.raises(KeyboardInterrupt):
            f.c.tick("demo")
    old = f.store.delivery(blocked["job_id"])
    assert not old.get("base_sha") and old["restart_checkout_sha"] != git(checkout, "rev-parse", "HEAD")
    old.pop("checkout_install")  # Old releases persisted only the pre-install transition.
    f.store.save_delivery(blocked["job_id"], old)
    note = checkout / "important-local-notes"
    if changed:
        note.write_text("Retain this work; it cannot be attributed to the saved replacement.\n")
    head = git(checkout, "rev-parse", "HEAD")
    f = reopen(autofix)[0]
    if changed:
        with pytest.raises(StageBlocked) as dirty:
            f.c.submit("demo", int(blocked["issue"].rsplit("/", 1)[-1]))
        assert dirty.value.code == "DirtyWorkspace" and note.read_text().startswith("Retain")
        assert git(checkout, "rev-parse", "HEAD") == head and scm.pushes == scm.creates == 0
    else:
        result = f.c.tick("demo")
        assert result["status"] == "published" and result["base_sha"] == git(base, "rev-parse", "HEAD")
        assert scm.pushes == scm.creates == 1


def test_legacy_oserror_repair_resumes_from_its_existing_receipt(autofix, monkeypatch):
    f, sandbox, scm, _, _ = autofix
    _, number = ready(autofix, discover_one(autofix))
    original = f.c.submit("demo", number)
    receipt = bot_receipt(f, scm, "pre-upgrade-worker-loss")
    scm.findings = [receipt]
    start = f.store.start_repair

    def interrupted(*args, **kwargs):
        start(*args, **kwargs)
        raise OSError("old worker disappeared after reservation")

    with monkeypatch.context() as patch:
        patch.setattr(f.store, "start_repair", interrupted)
        blocked = f.c.tick("demo")
    assert blocked["error_code"] == "OSError"
    blocked.pop("interrupted_error")
    blocked.pop("job_id")
    f.store.save_delivery(original["job_id"], blocked)
    sandbox.implementation = 'def add(left, right):\n    """Add the two inputs."""\n    return left + right\n'
    f = reopen(autofix)[0]
    result = f.c.tick("demo")
    assert result["status"] == "published" and result["draft_number"] == original["draft_number"]
    repair, = result["repairs"]
    assert repair["receipt"] == receipt.key and repair["attempt"] == repair["resume_attempts"] == 1
    assert scm.pushes == 2 and scm.creates == 1


def test_unlinked_retained_claim_must_belong_to_the_same_export(autofix):
    f, _, scm, _, _ = autofix
    original = discover_one(autofix)
    row = erase_current_claims(f, original["fingerprint"], producer_changes={})
    producer = f.store.completed_hunters("demo", row["hunter_proof"]["conversation_id"])[0]
    with f.store.db:
        f.store.db.execute("UPDATE stages SET input_sha='different-export' WHERE job_id=? AND stage='hunter'",
                           (producer["job_id"],))
    f = reopen(autofix)[0]
    assert not f._complete(f.store.finding(row["fingerprint"]))
    with pytest.raises(StageBlocked) as rejected:
        f.promote(row["fingerprint"])
    assert rejected.value.code == "VerificationRequired" and scm.writes == 0



@pytest.mark.parametrize("response", [json.dumps([{**CANDIDATE, "actual": "9\n"}]), "invalid JSON"])
def test_previously_persisted_synthetic_claim_is_not_a_producing_response(autofix, response):
    f, sandbox, scm, _, _ = autofix
    original = discover_one(autofix)
    row = f.store.finding(original["fingerprint"])
    producer = f.store.completed_hunters("demo", row["hunter_proof"]["conversation_id"])[0]
    with f.store.db:
        f.store.db.execute("UPDATE stages SET output=? WHERE job_id=? AND stage='hunter'",
                           (response, producer["job_id"]))
    # Earlier code could have persisted this synthetic candidate with that response's identity.
    assert row["hunter_claim"]["candidate"]["actual"] == "3\n"
    sandbox.candidates = []
    f = reopen(autofix)[0]
    assert not f._complete(f.store.finding(row["fingerprint"]))
    f.discover()
    after = f.store.finding(row["fingerprint"])
    assert not f._complete(after) and after["error_code"] == "NotReproduced" and scm.writes == 0
