"""Uncertain tracker writes retain their admission across searches and restarts."""
import json
from dataclasses import replace

import pytest

from test_autofix import autofix, discover_one
from test_autofix_recovery import reopen
from test_delivery import delivery
from oh_factory.errors import ConfigError, StageBlocked
from oh_factory.lease import Lease
from oh_factory.scm import git


def pending(autofix, monkeypatch, *, stored=True):
    f, _, scm, _, _ = autofix
    original = discover_one(autofix)
    create = scm.create_issue
    def lose(title, body):
        if stored:
            create(title, body)
        raise RuntimeError("response lost")
    with monkeypatch.context() as patch:
        patch.setattr(scm, "create_issue", lose)
        with pytest.raises(RuntimeError, match="response lost"):
            f.promote(original["fingerprint"])
    return f.store.finding(original["fingerprint"])


def outstanding(f):
    reservation = ("autofix:demo:scan", "test-owner")
    assert f.store.claim(*reservation, f.p.lease_seconds)
    with Lease(f.store, *reservation, f.p.lease_seconds) as lease:
        return f._outstanding(f.scm.remote_head("main"), lease)[0]


@pytest.mark.parametrize("stale", [False, True])
def test_lost_response_empty_search_restart_never_repeats_post(autofix, monkeypatch, stale):
    original = pending(autofix, monkeypatch)
    f, _, scm, _, base = reopen(autofix)
    f.policy.max_outstanding = 1
    if stale:
        (base / "README").write_text("New base\n")
        git(base, "commit", "-am", "docs: advance source")
    with monkeypatch.context() as patch:
        patch.setattr(scm, "find_issue", lambda marker: None)
        for _ in range(2):
            with pytest.raises(StageBlocked) as error:
                f.promote(original["fingerprint"])
            assert error.value.code == "PromotionCreateUncertain"
            assert outstanding(f) == 1
        assert f.discover()["status"] == "backpressure"
        assert f.store.finding(original["fingerprint"])["promotion_attempt"] == original["promotion_attempt"]
    linked = f.promote(original["fingerprint"])
    assert linked["promotion_attempt"]["state"] == "bound"
    assert linked["issue_number"] and scm.writes == len(scm.issues) == 1


def test_pending_payload_survives_incomplete_evidence(autofix, monkeypatch):
    original = pending(autofix, monkeypatch)
    f, _, scm, _, _ = autofix
    saved = f.store.finding(original["fingerprint"])
    saved.update(status="rejected", evidence={})
    # Model an interrupted/legacy evidence generation, without changing its write receipt.
    f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?",
                       (json.dumps(saved), saved["fingerprint"]))
    f.store.db.commit()
    with monkeypatch.context() as patch:
        patch.setattr(scm, "find_issue", lambda marker: None)
        assert outstanding(f) == 1
    linked = f.promote(original["fingerprint"])
    assert linked["issue_number"] and linked["status"] == "rejected"
    assert linked["promotion_attempt"]["body"] == original["promotion_attempt"]["body"]
    assert scm.writes == 1


@pytest.mark.parametrize("stored", [False, True])
def test_confirmed_unsent_recovery_binds_existing_or_retains_receipt(autofix, monkeypatch, stored):
    original = pending(autofix, monkeypatch, stored=stored)
    f, _, scm, _, _ = reopen(autofix)
    token = original["promotion_attempt"]["token"]
    result = f.reconcile_promotion(original["fingerprint"], token, confirmed_unsent="incident-123")
    again = f.reconcile_promotion(original["fingerprint"], token, confirmed_unsent="incident-123")
    assert result == again
    assert result["promotion_attempt"]["state"] == ("bound" if stored else "confirmed-unsent")
    if not stored:
        assert "promotion_intent" not in result
        assert result["promotion_attempt"]["incident"] == "incident-123"
        # Create a later uncertain attempt; the old confirmation cannot release it.
        with monkeypatch.context() as patch:
            patch.setattr(scm, "create_issue", lambda *args: (_ for _ in ()).throw(RuntimeError("lost")))
            with pytest.raises(RuntimeError):
                f.promote(original["fingerprint"])
        newer = f.store.finding(original["fingerprint"])
        assert newer["promotion_attempt"]["token"] != token
        assert newer["promotion_history"] == [result["promotion_attempt"]]
        with pytest.raises(StageBlocked) as error:
            f.reconcile_promotion(original["fingerprint"], token, confirmed_unsent="incident-123")
        assert error.value.code == "SourceMismatch"
        assert f.store.finding(original["fingerprint"]) == newer
    assert scm.writes == int(stored)


@pytest.mark.parametrize("legacy_gitlab", [False, True])
def test_legacy_intent_never_retries_or_synthesizes_recovery_token(autofix, monkeypatch, legacy_gitlab):
    original = pending(autofix, monkeypatch, stored=False)
    f, _, scm, _, _ = autofix
    if legacy_gitlab:
        f.p.scm = "gitlab"
        scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
        original["repo"] = "gitlab:" + scm.canonical_repo
    original.pop("promotion_attempt")
    f.store.db.execute("UPDATE autofix_findings SET data=? WHERE fingerprint=?",
                       (json.dumps(original), original["fingerprint"]))
    f.store.db.commit()
    with pytest.raises(StageBlocked) as error:
        f.promote(original["fingerprint"])
    assert error.value.code == "PromotionCreateUncertain"
    with pytest.raises(StageBlocked) as error:
        f.reconcile_promotion(original["fingerprint"], "invented", confirmed_unsent="incident-123")
    assert error.value.code == "SourceMismatch"
    assert outstanding(f) == 1 and scm.writes == 0


def test_gitlab_target_drift_cannot_reconcile_or_create(autofix, monkeypatch):
    f, _, scm, _, _ = autofix
    f.p.scm = "gitlab"
    scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
    original = pending(autofix, monkeypatch)
    assert original["promotion_attempt"]["target"] == ["demo", "gitlab:" + scm.canonical_repo + "#1", "main"]
    scm.canonical_repo = "https://gitlab.example/api/v4/projects/99"
    with pytest.raises(StageBlocked) as error:
        f.promote(original["fingerprint"])
    assert error.value.code == "SourceMismatch"
    assert outstanding(f) == 1 and scm.writes == 1


def test_recovery_requires_incident_exact_token_and_scan_lease(autofix, monkeypatch):
    original = pending(autofix, monkeypatch, stored=False)
    f = autofix[0]
    token = original["promotion_attempt"]["token"]
    for incident in ("", "   ", "x" * 201):
        with pytest.raises(ConfigError):
            f.reconcile_promotion(original["fingerprint"], token, confirmed_unsent=incident)
    assert f.store.claim("autofix:demo:scan", "other", 60)
    with pytest.raises(StageBlocked) as error:
        f.reconcile_promotion(original["fingerprint"], token, confirmed_unsent="incident-123")
    assert error.value.code == "LeaseActive"
    f.store.release("autofix:demo:scan", "other")
    with pytest.raises(StageBlocked) as error:
        f.reconcile_promotion(original["fingerprint"], "wrong", confirmed_unsent="incident-123")
    assert error.value.code == "SourceMismatch"
    assert f.store.finding(original["fingerprint"]) == original


@pytest.mark.parametrize("operation", ["promote", "reconcile"])
def test_lease_loss_during_search_cannot_settle(autofix, monkeypatch, operation):
    original = pending(autofix, monkeypatch)
    f, _, scm, _, _ = autofix
    find = scm.find_issue
    def lose(marker):
        f.store.db.execute("UPDATE leases SET owner='other' WHERE job_id='autofix:demo:scan'")
        f.store.db.commit()
        return find(marker)
    monkeypatch.setattr(scm, "find_issue", lose)
    with pytest.raises(StageBlocked) as error:
        if operation == "promote":
            f.promote(original["fingerprint"])
        else:
            f.reconcile_promotion(original["fingerprint"], original["promotion_attempt"]["token"],
                                  confirmed_unsent="incident-123")
    assert error.value.code == "LeaseLost"
    assert f.store.finding(original["fingerprint"]) == original and scm.writes == 1


def test_changed_marked_payload_stays_uncertain(autofix, monkeypatch):
    original = pending(autofix, monkeypatch)
    f, _, scm, _, _ = autofix
    number = next(iter(scm.issues))
    scm.issues[number] = replace(scm.issues[number], body="changed")
    # Return the edited object as a provider's marker search result.
    monkeypatch.setattr(scm, "find_issue", lambda marker: scm.issues[number])
    with pytest.raises(StageBlocked) as error:
        f.promote(original["fingerprint"])
    assert error.value.code == "RequirementsChanged"
    assert f.store.finding(original["fingerprint"]) == original and scm.writes == 1


def test_lease_lost_after_intent_save_prevents_post(autofix, monkeypatch):
    f, _, scm, _, _ = autofix
    original = discover_one(autofix)
    save = f.store.save_finding
    def lose(data, reservation, **kwargs):
        result = save(data, reservation, **kwargs)
        if data.get("promotion_attempt", {}).get("state") == "pending":
            f.store.db.execute("UPDATE leases SET owner='other' WHERE job_id='autofix:demo:scan'")
            f.store.db.commit()
        return result
    monkeypatch.setattr(f.store, "save_finding", lose)
    with pytest.raises(StageBlocked) as error:
        f.promote(original["fingerprint"])
    assert error.value.code == "LeaseLost"
    assert f.store.finding(original["fingerprint"])["promotion_attempt"]["state"] == "pending"
    assert scm.writes == 0


def test_recovery_cli_passes_exact_finding_token_and_incident(monkeypatch, capsys):
    from oh_factory import cli
    from oh_factory.autofix import AutofixFactory
    seen = {}
    monkeypatch.setattr(cli, "load_config", lambda path: type("Config", (), {"state_db": ":memory:"})())
    monkeypatch.setattr(cli, "Coordinator", lambda cfg, store: object())
    monkeypatch.setattr(AutofixFactory, "__init__", lambda *args: None)
    def reconcile(self, fingerprint, token, *, confirmed_unsent):
        seen.update(finding=fingerprint, token=token, incident=confirmed_unsent)
        return {"promotion_attempt": {"state": "confirmed-unsent"}}
    monkeypatch.setattr(AutofixFactory, "reconcile_promotion", reconcile)
    assert cli.main(["finding-reconcile-promotion", "-c", "unused", "--project", "demo",
                     "--finding", "finding", "--token", "token", "--confirmed-unsent", "incident"]) == 0
    assert seen == {"finding": "finding", "token": "token", "incident": "incident"}
    assert "confirmed-unsent" in capsys.readouterr().out


def test_discovery_reconciles_stale_pending_then_refreshes_existing_slot(autofix, monkeypatch):
    original = pending(autofix, monkeypatch)
    f, _, scm, _, base = autofix
    f.policy.max_outstanding = 1
    (base / "README").write_text("Changed base\n")
    git(base, "commit", "-am", "docs: advance source")
    refreshed = discover_one(autofix)
    assert refreshed["fingerprint"] == original["fingerprint"]
    assert refreshed["source_sha"] != original["source_sha"]
    assert refreshed["status"] == "verified"
    assert refreshed["issue_number"] and refreshed["promotion_attempt"]["state"] == "bound"
    assert f.promote(original["fingerprint"])["issue_number"] == refreshed["issue_number"]
    assert scm.writes == len(scm.issues) == 1


@pytest.mark.parametrize("explicit", [False, True])
def test_settled_unsent_receipt_unchanged_when_existing_issue_is_associated(autofix, monkeypatch, explicit):
    original = pending(autofix, monkeypatch, stored=False)
    f, _, scm, _, _ = autofix
    token = original["promotion_attempt"]["token"]
    settled = f.reconcile_promotion(original["fingerprint"], token, confirmed_unsent="incident-123")
    receipt = dict(settled["promotion_attempt"])
    issue = scm.create_issue("operator filed" if explicit else receipt["title"],
                             "operator text" if explicit else receipt["body"])
    linked = f.promote(original["fingerprint"], issue.number if explicit else None)
    assert linked["issue_number"] == issue.number
    assert linked["promotion_attempt"] == receipt
    assert f.reconcile_promotion(original["fingerprint"], token,
                                 confirmed_unsent="incident-123")["promotion_attempt"] == receipt
    assert scm.writes == 1


def test_definitive_create_rejection_releases_only_intent_and_retains_receipt(autofix, monkeypatch):
    f, _, scm, _, _ = autofix
    original = discover_one(autofix)
    def reject(*args):
        raise StageBlocked("GitHub issue create rejected (HTTP 422)", "MirrorCreateRejected")
    with monkeypatch.context() as patch:
        patch.setattr(scm, "create_issue", reject)
        with pytest.raises(StageBlocked) as error:
            f.promote(original["fingerprint"])
    assert error.value.code == "MirrorCreateRejected"
    rejected = f.store.finding(original["fingerprint"])
    assert rejected["promotion_attempt"]["state"] == "rejected"
    assert rejected["promotion_attempt"]["error_code"] == "MirrorCreateRejected"
    assert "promotion_intent" not in rejected
    assert rejected["evidence"] == original["evidence"]
    assert f.reconcile_promotion(original["fingerprint"], rejected["promotion_attempt"]["token"],
                                 confirmed_unsent="incident-123") == rejected
    linked = f.promote(original["fingerprint"])
    assert linked["promotion_history"] == [rejected["promotion_attempt"]]
    assert linked["promotion_attempt"]["token"] != rejected["promotion_attempt"]["token"]
    assert linked["promotion_attempt"]["state"] == "bound" and scm.writes == 1


def test_definitive_rejection_after_lease_loss_cannot_settle_intent(autofix, monkeypatch):
    f, _, scm, _, _ = autofix
    original = discover_one(autofix)
    def reject(*args):
        f.store.db.execute("UPDATE leases SET owner='other' WHERE job_id='autofix:demo:scan'")
        f.store.db.commit()
        raise StageBlocked("GitHub issue create rejected (HTTP 422)", "MirrorCreateRejected")
    monkeypatch.setattr(scm, "create_issue", reject)
    with pytest.raises(StageBlocked) as error:
        f.promote(original["fingerprint"])
    assert error.value.code == "LeaseLost"
    saved = f.store.finding(original["fingerprint"])
    assert saved["promotion_attempt"]["state"] == "pending"
    assert saved["promotion_intent"] == "create" and scm.writes == 0


def test_http_lost_issue_reply_preserves_receipt_across_restart(autofix, monkeypatch):
    import urllib.request
    from oh_factory.scm import GitHub
    from test_github_writes import respond

    f, _, scm, _, _ = autofix
    original = discover_one(autofix)
    create = scm.create_issue
    github = GitHub(scm.repo, "TEST_TOKEN", env={"TEST_TOKEN": "sentinel"})
    posts = []

    def request(handler, req):
        assert req.get_method() == "POST"
        posts.append(req)
        payload = json.loads(req.data)
        create(payload["title"], payload["body"])
        return respond(req, 201, b"{lost reply")

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    monkeypatch.setattr(scm, "create_issue", github.create_issue)
    with pytest.raises(StageBlocked) as error:
        f.promote(original["fingerprint"])
    assert error.value.code == "MirrorCreateUncertain"
    receipt = f.store.finding(original["fingerprint"])["promotion_attempt"]
    assert receipt["state"] == "pending"
    f, _, scm, _, _ = reopen(autofix)
    with monkeypatch.context() as patch:
        patch.setattr(scm, "find_issue", lambda marker: None)
        with pytest.raises(StageBlocked) as error:
            f.promote(original["fingerprint"])
        assert error.value.code == "PromotionCreateUncertain"
        assert f.store.finding(original["fingerprint"])["promotion_attempt"] == receipt
    linked = f.promote(original["fingerprint"])
    assert linked["promotion_attempt"]["state"] == "bound"
    assert linked["promotion_attempt"]["token"] == receipt["token"]
    assert len(posts) == scm.writes == len(scm.issues) == 1
