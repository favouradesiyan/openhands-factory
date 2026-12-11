"""GitLab numeric checkout receipts survive Autofix's staged replacement and reopen."""

from pathlib import Path

import pytest

from oh_factory.scm import git
from test_autofix import autofix  # noqa: F401
from test_delivery import delivery  # noqa: F401
from test_autofix_recovery import advance_fixture_base, reopen, reviewed_auth_failure
from test_gitlab import API, verified_checkout


@pytest.mark.parametrize("interrupt_at", [None, "parking", "installation", "missing-receipt"])
def test_gitlab_fresh_checkout_receipt_survives_installation(autofix, monkeypatch, interrupt_at):
    factory, _, scm, _, base = autofix
    factory.p.scm, factory.p.gitlab_api_url = "gitlab", API
    scm.canonical_repo = API + "/projects/42"
    scm.repo_aliases = {factory.p.repo, scm.canonical_repo}
    monkeypatch.setattr(scm, "checkout", verified_checkout(scm, scm.checkout))
    monkeypatch.setattr(scm, "require_safe_publication", lambda: None, raising=False)
    _, blocked = reviewed_auth_failure(autofix, monkeypatch)
    old = Path(blocked["workspace"])
    original_receipt = blocked["checkout_source"]
    advance_fixture_base(base)
    expected = git(base, "rev-parse", "HEAD")
    assert expected != original_receipt["sha"]
    assert factory.discover()["attempts"] == 1
    if interrupt_at:
        rename = Path.rename
        with monkeypatch.context() as patch:
            def move(source, target):
                result = rename(source, target)
                if ((interrupt_at == "parking" and source == old)
                        or (interrupt_at in ("installation", "missing-receipt") and target == old)):
                    raise KeyboardInterrupt
                return result
            patch.setattr(Path, "rename", move)
            with pytest.raises(KeyboardInterrupt):
                factory.c.tick("demo")
        checkpoint = factory.store.delivery(blocked["job_id"])
        receipt = checkpoint["checkout_install"]["checkout_source"]
        assert receipt == {"destination": scm.canonical_repo, "base": "main", "sha": expected}
        if interrupt_at == "missing-receipt":
            checkpoint["checkout_install"].pop("checkout_source")
            factory.store.save_delivery(blocked["job_id"], checkpoint)
        factory = reopen((factory, *autofix[1:]))[0]
        monkeypatch.setattr(scm, "checkout", lambda *a: pytest.fail("prepared checkout must be reused"))
    if interrupt_at == "missing-receipt":
        from oh_factory.errors import StageBlocked
        with pytest.raises(StageBlocked) as error:
            factory.c.submit("demo", int(blocked["job_id"].rsplit("-", 1)[1]))
        assert error.value.code == "CheckoutSourceUnverified"
        assert "base_sha" not in factory.store.delivery(blocked["job_id"])
        assert scm.pushes == scm.creates == 0
        return
    result = factory.c.tick("demo")
    assert result["status"] == "published", result
    assert result["checkout_source"] == {"destination": scm.canonical_repo, "base": "main", "sha": expected}
    assert result["base_sha"] == expected
    assert scm.pushes == scm.creates == 1
    backup, = map(Path, result["previous_checkouts"])
    assert git(backup, "rev-parse", "HEAD") == blocked["reviewed_sha"]
    factory = reopen((factory, *autofix[1:]))[0]
    assert factory.store.delivery(blocked["job_id"])["checkout_source"] == result["checkout_source"]
