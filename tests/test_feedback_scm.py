"""Provider record normalization, using mocked transports only."""

import json

import pytest

from github_router import GitHubRouter
from oh_factory.feedback import DIAGNOSTIC_LIMIT, diagnostic_text
from oh_factory.errors import StageBlocked

from test_scm import github, draft_json as base_gh_draft
from test_gitlab import gitlab, draft_json as gl_draft, PROJECT, Trace
from test_delivery import delivery


BOTS = {"qodo[bot]": 42}
ACTOR = {"login": "qodo[bot]", "id": 42, "type": "Bot"}
HEAD_SHA = "a" * 40
OLD_SHA = "b" * 40


def gh_draft(**extra):
    data = base_gh_draft(**extra)
    data["head"]["sha"] = HEAD_SHA
    return data


@pytest.mark.parametrize("text,token", [
    ("sentinel" * 2000, "sentinel"),
    ("long-publisher-token" * 1000, "long-publisher-token"),
])
def test_diagnostic_bounds_and_truncation_survive_redaction(text, token):
    output = diagnostic_text(text, token)
    assert len(output) <= DIAGNOSTIC_LIMIT and output.startswith("[truncated;")
    assert token not in output


def check(id=1, **extra):
    return {"id": id, "head_sha": HEAD_SHA, "name": "tests", "status": "completed",
            "conclusion": "failure", "app": {"id": 15368, "slug": "github-actions"}, **extra}


def workflow(id=1, **extra):
    return {"id": id, "run_number": id, "run_attempt": 1, "head_sha": HEAD_SHA,
            "workflow_id": 123, "event": "pull_request", "head_branch": "factory/issue-3",
            "status": "completed", "conclusion": "failure", "name": "tests",
            "repository": {"full_name": "owner/repo"},
            "head_repository": {"full_name": "owner/repo"}, **extra}


def github_records(github, monkeypatch, *, reviews=(), comments=(), checks=(), workflows=(), total=None,
                   jobs=(), logs=None, annotations=(), sha=HEAD_SHA):
    calls = []
    router = GitHubRouter(monkeypatch)
    prefix = f"/repos/{github.repo}"
    for resource, records in (("reviews", reviews), ("comments", comments)):
        router.add(f"{prefix}/pulls/7/{resource}", list(records), {"per_page": 100, "page": 1})
    router.add(f"{prefix}/commits/{sha}/check-runs", {"check_runs": list(checks), "total_count": len(checks)},
               {"per_page": 100, "page": 1, "filter": "all"})
    router.add(f"{prefix}/actions/runs", lambda: {"workflow_runs": list(workflows),
               "total_count": len(workflows) if total is None else total},
               {"head_sha": sha, "per_page": 100, "page": 1})
    if total is not None and total > len(workflows):
        router.add(f"{prefix}/actions/runs", {"workflow_runs": [], "total_count": total},
                   {"head_sha": sha, "per_page": 100, "page": 2})
    for run in workflows:
        for attempt in (1, 2):
            router.add(f"{prefix}/actions/runs/{run['id']}/attempts/{attempt}/jobs",
                       {"jobs": list(jobs), "total_count": len(jobs)}, {"per_page": 100, "page": 1})
    for run in checks:
        router.add(f"{prefix}/check-runs/{run['id']}/annotations", list(annotations), {"per_page": 100})
    original = router.request
    def request(token, method, path, params=None, **kwargs):
        from urllib.parse import urlencode
        visible = {k: v for k, v in (params or {}).items() if k != "page" or "/actions/runs" in path and "/jobs" not in path}
        calls.append(path.lstrip("/") + ("?" + urlencode(visible) if visible else ""))
        return original(token, method, path, params, **kwargs)
    monkeypatch.setattr("oh_factory._vendor.github_client.github_request", request)
    def api(path, method="GET", data=None, raw=False):
        assert method == "GET" and data is None and raw and path.endswith("/logs")
        calls.append(path)
        return diagnostic_text((logs or {})[int(path.split("/")[-2])], github.token)
    monkeypatch.setattr(github, "_api", api)
    return calls


@pytest.mark.parametrize("actor,sha,state,count", [
    (ACTOR, HEAD_SHA, "CHANGES_REQUESTED", 1),
    ({**ACTOR, "id": 43}, HEAD_SHA, "CHANGES_REQUESTED", 0),
    ({**ACTOR, "login": "qodo-lookalike[bot]"}, HEAD_SHA, "CHANGES_REQUESTED", 0),
    ({**ACTOR, "type": "User"}, HEAD_SHA, "CHANGES_REQUESTED", 0),
    (ACTOR, OLD_SHA, "CHANGES_REQUESTED", 0),
    (ACTOR, HEAD_SHA, "DISMISSED", 0),
    (ACTOR, HEAD_SHA, "APPROVED", 0),
])
def test_github_verifies_bot_metadata_and_native_review_commit(github, monkeypatch, actor, sha, state, count):
    review = {"id": 7, "user": actor, "commit_id": sha, "state": state,
              "body": "Head: reviewed. Please fix validation."}
    github_records(github, monkeypatch, reviews=[review])
    snapshot = github.feedback(github._draft(gh_draft()), BOTS)
    assert len(snapshot.findings) == count
    if count:
        f = snapshot.findings[0]
        assert f.actor_id == 42 and f.bot and f.sha == HEAD_SHA
        assert f.trusted(github._draft(gh_draft()), BOTS)


def test_new_github_review_supersedes_a_request_for_changes(github, monkeypatch):
    reviews = [{"id": 7, "user": ACTOR, "commit_id": HEAD_SHA, "state": "CHANGES_REQUESTED", "body": "Fix"},
               {"id": 8, "user": ACTOR, "commit_id": HEAD_SHA, "state": "APPROVED", "body": "Fixed"}]
    github_records(github, monkeypatch, reviews=reviews)
    assert not github.feedback(github._draft(gh_draft()), BOTS).findings


def test_github_inline_comments_need_exact_original_head(github, monkeypatch):
    comments = [{"id": 9, "user": ACTOR, "commit_id": HEAD_SHA, "body": "Fix this"},
                {"id": 10, "user": ACTOR, "commit_id": HEAD_SHA, "original_commit_id": OLD_SHA, "body": "Old"},
                {"id": 11, "user": ACTOR, "body": "SHA: reviewed"}]
    github_records(github, monkeypatch, comments=comments)
    snapshot = github.feedback(github._draft(gh_draft()), BOTS)
    assert [f.id for f in snapshot.findings] == ["comments:9"]


@pytest.mark.parametrize("new", [check(2, status="queued", conclusion=None), check(2, conclusion="success")])
def test_latest_check_supersedes_failure_without_a_start_timestamp(github, monkeypatch, new):
    github_records(github, monkeypatch, checks=[check(), new, check(3, head_sha=OLD_SHA)])
    snapshot = github.feedback(github._draft(gh_draft()), {})
    assert not snapshot.findings
    assert snapshot.ci == ("passed" if new["conclusion"] == "success" else "pending")


def test_distinct_check_apps_do_not_mask_failures(github, monkeypatch):
    github_records(github, monkeypatch, checks=[check(), check(2, conclusion="success", app={"id": 99, "slug": "other-app"})])
    snapshot = github.feedback(github._draft(gh_draft()), {})
    assert len(snapshot.findings) == 1 and snapshot.ci == "failed"
    assert snapshot.findings[0].source == "github-check"


@pytest.mark.parametrize("conclusion", ["action_required", "cancelled", "unknown", "neutral", "skipped"])
def test_non_actionable_ci_never_starts_a_code_repair(github, monkeypatch, conclusion):
    github_records(github, monkeypatch, checks=[check(conclusion=conclusion)])
    assert not github.feedback(github._draft(gh_draft()), {}).findings


def test_old_sha_never_proves_current_ci_green(github, monkeypatch):
    github_records(github, monkeypatch, workflows=[workflow(head_sha=OLD_SHA, conclusion="success")],
                   checks=[check(head_sha=OLD_SHA, conclusion="success")])
    snapshot = github.feedback(github._draft(gh_draft()), {})
    assert not snapshot.findings and snapshot.ci == "pending"


def test_watchdog_incomplete_workflow_inventory_fails_closed(github, monkeypatch):
    github_records(github, monkeypatch, workflows=[workflow(conclusion="success")], total=2)
    with pytest.raises(StageBlocked, match="incomplete workflow_runs inventory"):
        github.feedback(github._draft(gh_draft()), {})


def test_green_push_cannot_hide_failing_pr_workflow(github, monkeypatch):
    github_records(github, monkeypatch, workflows=[workflow(), workflow(2, event="push", conclusion="success")])
    snapshot = github.feedback(github._draft(gh_draft()), {})
    assert snapshot.ci == "failed" and len(snapshot.findings) == 1
    assert snapshot.findings[0].source == "github-workflow"


@pytest.mark.parametrize("extra", [
    {"head_repository": {"full_name": "fork/repo"}}, {"head_branch": "other"},
    {"repository": {"full_name": "other/repo"}},
])
def test_github_workflow_origin_is_verified_before_repair(github, monkeypatch, extra):
    github_records(github, monkeypatch, workflows=[workflow(**extra)])
    assert not github.feedback(github._draft(gh_draft()), {}).findings


def test_github_rerun_attempt_is_a_distinct_receipt(github, monkeypatch):
    run = workflow()
    calls = github_records(github, monkeypatch, workflows=[run])
    first = github.feedback(github._draft(gh_draft()), {}).findings[0]
    run["run_attempt"] = 2
    second = github.feedback(github._draft(gh_draft()), {}).findings[0]
    assert first.id == "1:1" and second.id == "1:2"
    assert "repos/owner/repo/actions/runs/1/attempts/1/jobs?per_page=100" in calls
    assert "repos/owner/repo/actions/runs/1/attempts/2/jobs?per_page=100" in calls
    assert first.key != second.key


def gitlab_records(gitlab, monkeypatch, *, discussions=(), pipelines=(), jobs=(), user=None, traces=None):
    calls = []
    gitlab._project_data = PROJECT
    def api(path, method="GET", data=None, params=None, pages=False):
        assert method == "GET" and data is None
        calls.append(path)
        if path == "/users/42":
            return user or {"id": 42, "username": "qodo[bot]", "bot": True}
        if path.endswith("/discussions"):
            assert pages
            return list(discussions)
        if path.endswith("/merge_requests/7/pipelines"):
            assert pages
            return list(pipelines)
        if path.endswith("/jobs"):
            assert pages and params == {"include_retried": "false"}
            return list(jobs)
        if "/pipelines/" in path:
            return next(p for p in pipelines if str(p["id"]) == path.rsplit("/", 1)[-1])
        pytest.fail(f"Unexpected API read: {path}")
    monkeypatch.setattr(gitlab, "_api", api)
    def trace(method, path, *, read, handlers):
        assert method == "GET" and handlers
        calls.append(path)
        return read(Trace((traces or {}).get(int(path.split("/")[-2]), b"")))
    monkeypatch.setattr(gitlab.transport, "request", trace)
    return calls


def pipeline(id=1, **extra):
    return {"id": id, "sha": "reviewed", "ref": "factory/issue-3", "project_id": 42,
            "source": "merge_request_event", "status": "failed", **extra}


def note(**extra):
    return {"id": 7, "author": {"id": 42, "username": "qodo[bot]"},
            "position": {"head_sha": "reviewed"}, "body": "Fix validation.",
            "resolved": False, "system": False, **extra}


@pytest.mark.parametrize("changes,user,count", [
    ({}, None, 1), ({"position": {"head_sha": "old"}}, None, 0),
    ({"position": None, "body": "SHA reviewed"}, None, 0),
    ({"resolved": True}, None, 0), ({"system": True}, None, 0),
    ({"author": {"id": 43, "username": "qodo[bot]"}}, None, 0),
    ({}, {"id": 42, "username": "qodo[bot]", "bot": False}, 0),
    ({}, {"id": 43, "username": "qodo[bot]", "bot": True}, 0),
])
def test_gitlab_diff_notes_verify_native_head_and_authoritative_user(gitlab, monkeypatch, changes, user, count):
    gitlab_records(gitlab, monkeypatch, discussions=[{"notes": [note(**changes)]}], user=user)
    snapshot = gitlab.feedback(gitlab._draft(gl_draft()), BOTS)
    assert len(snapshot.findings) == count
    if count:
        assert snapshot.findings[0].trusted(gitlab._draft(gl_draft()), BOTS)


def test_gitlab_ci_failure_normalizes_failed_jobs(gitlab, monkeypatch):
    calls = gitlab_records(gitlab, monkeypatch, pipelines=[pipeline()], jobs=[
        {"id": 9, "name": "tests", "status": "failed", "commit": {"id": "reviewed"}, "failure_reason": "script_failure"},
        {"id": 10, "status": "failed", "allow_failure": True, "commit": {"id": "reviewed"}},
        {"id": 11, "status": "failed", "commit": {"id": "old"}},
    ], traces={9: b"AssertionError: integration expected validation error"})
    snapshot = gitlab.feedback(gitlab._draft(gl_draft()), {})
    assert snapshot.ci == "failed"
    assert len(snapshot.findings) == 1 and snapshot.findings[0].id == "9"
    assert snapshot.findings[0].source == "gitlab-job"
    assert json.loads(snapshot.findings[0].body)["trace"] == "AssertionError: integration expected validation error"
    assert [c for c in calls if c.endswith("/trace")] == [gitlab._path("jobs/9/trace")]


@pytest.mark.parametrize("status,ci", [("pending", "pending"), ("success", "passed")])
def test_gitlab_new_pipeline_supersedes_failed_attempt(gitlab, monkeypatch, status, ci):
    gitlab_records(gitlab, monkeypatch, pipelines=[pipeline(), pipeline(2, status=status)])
    snapshot = gitlab.feedback(gitlab._draft(gl_draft()), {})
    assert not snapshot.findings and snapshot.ci == ci


@pytest.mark.parametrize("changes", [{"sha": "old"}, {"ref": "other"}, {"project_id": 99}])
def test_gitlab_foreign_stale_pipelines_cannot_trigger_repairs(gitlab, monkeypatch, changes):
    gitlab_records(gitlab, monkeypatch, pipelines=[pipeline(**changes)])
    snapshot = gitlab.feedback(gitlab._draft(gl_draft()), {})
    assert not snapshot.findings and snapshot.ci == "pending"


def test_gitlab_green_branch_pipeline_does_not_hide_failed_mr_pipeline(gitlab, monkeypatch):
    gitlab_records(gitlab, monkeypatch, pipelines=[pipeline(), pipeline(2, source="push", status="success")])
    snapshot = gitlab.feedback(gitlab._draft(gl_draft()), {})
    assert snapshot.ci == "failed" and len(snapshot.findings) == 1
    assert snapshot.findings[0].source == "gitlab-pipeline"


def test_gitlab_native_mr_head_ref_triggers_same_head_feedback(gitlab, monkeypatch):
    gitlab_records(gitlab, monkeypatch, pipelines=[pipeline(ref="refs/merge-requests/7/head")])
    snapshot = gitlab.feedback(gitlab._draft(gl_draft()), {})
    assert snapshot.ci == "failed" and len(snapshot.findings) == 1
    assert snapshot.findings[0].sha == "reviewed"


@pytest.mark.parametrize("changes", [
    {"ref": "refs/merge-requests/8/head"},
    {"ref": "refs/merge-requests/7/head", "source": "push"},
    {"ref": "refs/merge-requests/7/merge", "sha": "synthetic-merge", "status": "success"},
])
def test_gitlab_other_mr_and_synthetic_merge_refs_are_not_head_evidence(gitlab, monkeypatch, changes):
    gitlab_records(gitlab, monkeypatch, pipelines=[pipeline(**changes)])
    snapshot = gitlab.feedback(gitlab._draft(gl_draft()), {})
    assert snapshot.ci == "pending" and not snapshot.findings


@pytest.mark.parametrize("same_run", [False, True])
def test_pending_workflow_rerun_supersedes_leftover_failed_checks(github, monkeypatch, same_run):
    failed_check = check(check_suite={"id": 10})
    old = workflow(check_suite_id=10)
    new = workflow(1 if same_run else 2, check_suite_id=10 if same_run else 20,
                   status="queued", conclusion=None, run_attempt=2)
    github_records(github, monkeypatch, checks=[failed_check], workflows=[new] if same_run else [old, new])
    snapshot = github.feedback(github._draft(gh_draft()), {})
    assert snapshot.ci == "pending" and not snapshot.findings


def job(id=9, **extra):
    return {"id": id, "run_id": 1, "run_attempt": 1, "head_sha": HEAD_SHA,
            "name": "integration", "status": "completed", "conclusion": "failure", **extra}


def test_github_workflow_fetches_only_verified_failed_attempt_logs(github, monkeypatch):
    calls = github_records(github, monkeypatch, workflows=[workflow(run_attempt=2)], jobs=[
        job(run_attempt=2), job(10), job(11, run_attempt=2, head_sha=OLD_SHA),
        job(12, run_attempt=2, run_id=99), job(13, run_attempt=2, conclusion="success"),
        job(14, run_attempt=2, status="in_progress"),
    ], logs={9: "AssertionError: integration expected validation error"})
    f, = github.feedback(github._draft(gh_draft()), {}).findings
    details = json.loads(f.body)
    assert details["jobs"][0]["log"] == "AssertionError: integration expected validation error"
    assert "repos/owner/repo/actions/runs/1/attempts/2/jobs?per_page=100" in calls
    assert [c for c in calls if c.endswith("/logs")] == ["repos/owner/repo/actions/jobs/9/logs"]
    assert f.key == github.feedback(github._draft(gh_draft()), {}).findings[0].key


def test_github_check_fetches_bounded_annotations_without_following_supplied_urls(github, monkeypatch):
    annotation = {"path": "answer.py", "start_line": 2, "end_line": 2,
                  "annotation_level": "failure", "message": "AssertionError: integration validation",
                  "raw_details": "x" * (DIAGNOSTIC_LIMIT * 2) + " actionable tail sentinel"}
    calls = github_records(github, monkeypatch, checks=[check(output={"annotations_url": "https://evil.example"})],
                           annotations=[annotation] * 100)
    f, = github.feedback(github._draft(gh_draft()), {}).findings
    details = json.loads(f.body)
    assert len(details["annotations"]) <= DIAGNOSTIC_LIMIT
    assert details["annotations"].startswith("[truncated;")
    assert "actionable tail [REDACTED]" in details["annotations"]
    assert details["annotations_truncated"]
    assert "sentinel" not in f.body
    assert calls[-1] == "repos/owner/repo/check-runs/1/annotations?per_page=100"


def test_github_workflow_diagnostics_limit_failed_jobs(github, monkeypatch):
    calls = github_records(github, monkeypatch, workflows=[workflow()],
                           jobs=[job(i) for i in range(1, 13)], logs={i: "failed" for i in range(1, 11)})
    f, = github.feedback(github._draft(gh_draft()), {}).findings
    details = json.loads(f.body)
    assert len(details["jobs"]) == 10 and details["jobs_truncated"]
    assert len([c for c in calls if c.endswith("/logs")]) == 10


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_untrusted_or_stale_ci_does_not_fetch_diagnostics(github, gitlab, monkeypatch, provider):
    if provider == "github":
        calls = github_records(github, monkeypatch,
            workflows=[workflow(head_repository={"full_name": "fork/repo"}), workflow(2, head_sha=OLD_SHA)],
            checks=[check(2, head_sha=OLD_SHA)])
        snapshot = github.feedback(github._draft(gh_draft()), {})
    else:
        calls = gitlab_records(gitlab, monkeypatch, pipelines=[pipeline(project_id=99), pipeline(2, sha=OLD_SHA)])
        snapshot = gitlab.feedback(gitlab._draft(gl_draft()), {})
    assert not snapshot.findings
    assert not any("/logs" in c or "/trace" in c or "/annotations" in c or "/attempts/" in c for c in calls)


@pytest.mark.parametrize("provider", ["github-workflow", "github-check", "gitlab-job"])
def test_log_only_defect_reaches_independent_verification_and_same_branch_repair(
        delivery, github, gitlab, monkeypatch, provider):
    from test_feedback import publish, repair

    cfg, store, scm, agents, c = delivery
    if provider == "gitlab-job":
        cfg.projects["demo"].scm = "gitlab"
        scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
        scm.repo_aliases = {cfg.projects["demo"].repo, scm.canonical_repo}
    old = publish(delivery)
    sha = old["reviewed_sha"]
    evidence = "AssertionError: integration expected validation error"
    adapter = gitlab if provider == "gitlab-job" else github
    adapter.repo = scm.draft.repo
    if provider == "gitlab-job":
        gitlab_records(adapter, monkeypatch, pipelines=[pipeline(sha=sha)], jobs=[
            {"id": 9, "name": "integration", "status": "failed", "commit": {"id": sha},
             "failure_reason": "script_failure"},
        ], traces={9: evidence.encode()})
    else:
        github_records(adapter, monkeypatch, sha=sha,
            workflows=[workflow(head_sha=sha)] if provider == "github-workflow" else [],
            checks=[check(head_sha=sha)] if provider == "github-check" else [],
            jobs=[job(head_sha=sha)], logs={9: evidence},
            annotations=[{"path": "answer.py", "message": evidence}])
    monkeypatch.setattr(scm, "feedback", adapter.feedback)
    original_factory = agents.factory
    prompts = []
    def factory(*args):
        agent = original_factory(*args)
        original_run = agent.run_stage
        def run(prompt, *args, **kwargs):
            prompts.append(prompt)
            return original_run(prompt, *args, **kwargs)
        agent.run_stage = run
        return agent
    c.executor_factory = factory
    repair(delivery)
    result = c.tick("demo", scm)
    assert result["status"] == "published", result
    verifier = next(p for p in prompts if p.startswith("Independently verify"))
    implementer = next(p for p in prompts if "Repair the independently confirmed finding" in p)
    assert evidence in verifier and evidence in implementer
    assert "do not edit files" in verifier.lower() and "or contact SCM" in verifier
    assert len(result["repairs"]) == 1 and scm.pushes == 2
    assert result["branch"] == old["branch"] and result["draft_number"] == old["draft_number"]
    assert result["reviewed_sha"] != sha
    assert result["checks"]["sha"] == store.stages(result["job_id"])[-1].input_sha == result["reviewed_sha"]


@pytest.mark.parametrize("provider", ["github-workflow", "github-check", "gitlab-job"])
def test_diagnostic_read_failure_is_retryable_without_consuming_receipt(
        delivery, github, gitlab, monkeypatch, provider):
    from oh_factory.errors import StageBlocked
    from test_feedback import publish, restart

    cfg, _, scm, agents, _ = delivery
    if provider == "gitlab-job":
        cfg.projects["demo"].scm = "gitlab"
        scm.canonical_repo = "https://gitlab.example/api/v4/projects/42"
        scm.repo_aliases = {cfg.projects["demo"].repo, scm.canonical_repo}
    old = publish(delivery)
    sha = old["reviewed_sha"]
    adapter = gitlab if provider == "gitlab-job" else github
    adapter.repo = scm.draft.repo
    if provider == "gitlab-job":
        gitlab_records(adapter, monkeypatch, pipelines=[pipeline(sha=sha)], jobs=[
            {"id": 9, "status": "failed", "commit": {"id": sha}},
        ])
        original = adapter.transport.request
        def unavailable(*args, **kwargs):
            raise StageBlocked("diagnostics unavailable", "SCMFailed")
        monkeypatch.setattr(adapter.transport, "request", unavailable)
        restore = lambda: monkeypatch.setattr(adapter.transport, "request", original)
    else:
        github_records(adapter, monkeypatch, sha=sha,
            workflows=[workflow(head_sha=sha)] if provider == "github-workflow" else [],
            checks=[check(head_sha=sha)] if provider == "github-check" else [],
            jobs=[job(head_sha=sha)], logs={9: "failure evidence"})
        seam = "_get" if provider == "github-check" else "_api"
        original = getattr(adapter, seam)
        def unavailable(path, *args, **kwargs):
            if path.endswith("/logs") or path.endswith("/annotations"):
                raise StageBlocked("diagnostics unavailable", "SCMFailed")
            return original(path, *args, **kwargs)
        monkeypatch.setattr(adapter, seam, unavailable)
        restore = lambda: monkeypatch.setattr(adapter, seam, original)
    monkeypatch.setattr(scm, "feedback", adapter.feedback)
    result = delivery[-1].submit("demo", 3, scm)
    assert result["error_code"] == "SCMFailed"
    assert not result.get("feedback_receipts") and not result.get("repairs")
    assert len(agents.calls) == 4 and scm.pushes == 1 and result["reviewed_sha"] == sha
    delivery = restart(delivery)
    restore()
    agents.replies["diff_reviewer"] = "Infrastructure issue.\nVERDICT: REJECT"
    result = delivery[-1].submit("demo", 3, scm)
    assert result["status"] == "published", result
    # The settled draft resumes feedback immediately without repeating publication.
    assert len(result["feedback_receipts"]) == 1 and len(agents.calls) == 5
    assert scm.pushes == 1 and result["reviewed_sha"] == sha
    assert delivery[-1].tick("demo", scm) is None
    assert len(agents.calls) == 5 and scm.pushes == 1
