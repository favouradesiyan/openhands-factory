import pytest
from oh_factory.errors import StageBlocked
from test_delivery import delivery, submit
from test_feedback import finding, publish, restart
from test_gitlab import API

def test_interrupted_verifier_is_settled_on_admission_failure(delivery, monkeypatch):
    cfg, store, scm, agents, _ = delivery
    project = cfg.projects["demo"]
    project.scm = "gitlab"
    project.gitlab_api_url = API
    scm.canonical_repo = API + "/projects/42"
    scm.repo_aliases = {project.repo, scm.canonical_repo}
    published = publish(delivery)
    feedback = finding(delivery)
    scm.findings = [feedback]
    def interrupt(workspace):
        raise KeyboardInterrupt()
    agents.hooks["diff_reviewer"] = interrupt
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    del agents.hooks["diff_reviewer"]
    reopened = restart(delivery)
    store = reopened[1]
    calls = list(agents.calls)
    job = f"{published['job_id']}:feedback:{feedback.key}"
    from conftest import reconcile_delivery
    reconcile_delivery(reopened)
    prior = store.stages(job)[0]
    def deny():
        raise StageBlocked("fixture denial", "GitLabPublicationUnverified")
    monkeypatch.setattr(scm, "require_safe_publication", deny)
    blocked = submit(reopened)
    assert blocked["error_code"] == "GitLabPublicationUnverified"
    assert agents.calls == calls
    job = f"{published['job_id']}:feedback:{feedback.key}"
    run = store.db.execute("SELECT status, error_code FROM runs WHERE job_id=?", (job,)).fetchone()
    row = store.stages(job)[0]
    assert (tuple(run), row.status, row.error_code) == (("blocked", blocked["error_code"]), "blocked", blocked["error_code"])

    assert row.attempts == prior.attempts
    if prior.model is None:
        assert None in store.contributing_models(job, "diff_reviewer")
