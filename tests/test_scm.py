"""GitHub wire format and guarded publication without network or pushes."""

import json
import subprocess

import pytest

from oh_factory.errors import StageBlocked
from oh_factory.scm import GitHub
from test_delivery import FakeSCM


@pytest.fixture
def github():
    return GitHub("owner/repo", "PUBLISHER_SECRET", env={"PUBLISHER_SECRET": "sentinel"})


def issue_json(number=3, **extra):
    return {"number": number, "title": "Title", "body": "Body", "html_url": f"https://github.com/owner/repo/issues/{number}",
            "labels": [{"name": "factory:ready"}], "state": "open", **extra}


def draft_json(**extra):
    return {"number": 7, "html_url": "https://github.com/owner/repo/pull/7",
            "base": {"repo": {"full_name": "owner/repo"}, "ref": "main"},
            "head": {"repo": {"full_name": "owner/repo"}, "ref": "factory/issue-3", "sha": "reviewed"},
            "body": "<!-- oh-factory issue: https://github.com/owner/repo/issues/3 -->",
            "draft": True, "state": "open", **extra}


def test_api_uses_explicit_publisher_environment(github, monkeypatch):
    def run(command, **kwargs):
        assert command[:5] == ["gh", "api", "--hostname", "github.com", "repos/owner/repo/issues/3"]
        assert kwargs["env"]["GH_TOKEN"] == "sentinel"
        return subprocess.CompletedProcess(command, 0, json.dumps(issue_json()), "")
    monkeypatch.setattr(subprocess, "run", run)
    assert github.get_issue(3).number == 3
    assert "sentinel" not in github.agent_env.values()


def test_job_logs_use_existing_transport_and_retain_a_bounded_redacted_tail(github, monkeypatch):
    from oh_factory.feedback import DIAGNOSTIC_LIMIT

    def run(command, **kwargs):
        assert command == ["gh", "api", "--hostname", "github.com",
                           "repos/owner/repo/actions/jobs/9/logs", "--method", "GET"]
        assert kwargs["env"]["GH_TOKEN"] == "sentinel" and kwargs["timeout"] == 120
        kwargs["stdout"].write(b"setup\n" * DIAGNOSTIC_LIMIT + b"\xff\nAssertionError: broken sentinel\n")
        return subprocess.CompletedProcess(command, 0, None, "")
    monkeypatch.setattr(subprocess, "run", run)
    log = github._api("repos/owner/repo/actions/jobs/9/logs", raw=True)
    assert len(log) <= DIAGNOSTIC_LIMIT and log.startswith("[truncated;")
    assert log.endswith("AssertionError: broken [REDACTED]\n") and "sentinel" not in log


@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_log_transport_failures_never_return_error_output(github, monkeypatch, failure):
    def run(command, **kwargs):
        kwargs["stdout"].write(b"sentinel")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 120, output="sentinel")
        return subprocess.CompletedProcess(command, 1, None, "sentinel")
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(StageBlocked) as error:
        github._api("repos/owner/repo/actions/jobs/9/logs", raw=True)
    assert "sentinel" not in str(error.value)


def test_intake_paginates_and_excludes_pull_requests(github, monkeypatch):
    def api(path, **kwargs):
        assert "labels=factory%3Aready" in path and kwargs["pages"]
        return [[issue_json(), issue_json(4, pull_request={})], [issue_json(5)]]
    monkeypatch.setattr(github, "_api", api)
    assert [i.number for i in github.eligible_issues("factory:ready")] == [3, 5]


def test_explicit_source_cannot_be_a_pr(github, monkeypatch):
    monkeypatch.setattr(github, "_api", lambda *a, **kw: issue_json(pull_request={}))
    with pytest.raises(StageBlocked, match="must be an issue"):
        github.get_issue(3)


def test_lookup_uses_stable_branch_and_rejects_ambiguity(github, monkeypatch):
    def api(path, **kwargs):
        assert "state=all" in path and "owner%3Afactory%2Fissue-3" in path
        return [[draft_json()]]
    monkeypatch.setattr(github, "_api", api)
    assert github.find_draft("factory/issue-3").sha == "reviewed"
    monkeypatch.setattr(github, "_api", lambda *a, **kw: [[draft_json(), draft_json()]])
    with pytest.raises(StageBlocked, match="multiple PRs"):
        github.find_draft("factory/issue-3")


def test_remote_lookup_does_not_accept_prefix_matches(github, monkeypatch):
    monkeypatch.setattr(github, "_api", lambda *a, **kw: [
        {"ref": "refs/heads/factory/issue-30", "object": {"sha": "other"}}
    ])
    assert github.remote_head("factory/issue-3") is None


@pytest.mark.parametrize("expected", [None, "previous"])
def test_push_uses_trusted_repo_and_exact_remote_lease(github, monkeypatch, tmp_path, expected):
    calls = []
    def fake_git(workspace, *args, env):
        calls.append((workspace, args, env))
        if args[0] != "push":
            assert "sentinel" not in env.values()
        return ""
    monkeypatch.setattr("oh_factory.scm.git", fake_git)
    monkeypatch.setattr(github, "_push", fake_git)
    github.push(tmp_path, "factory/issue-3", "reviewed", expected)
    workspace, args, env = calls[-1]
    assert workspace != tmp_path
    assert args == ("push", f"--force-with-lease=refs/heads/factory/issue-3:{expected or ''}",
                    "https://github.com/owner/repo.git", "reviewed:refs/heads/factory/issue-3")
    assert env["GH_TOKEN"] == "sentinel"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert not (tmp_path / ".git").exists()


@pytest.mark.parametrize("existing", [False, True])
def test_publication_creates_or_updates_one_linked_draft(github, monkeypatch, existing):
    issue = FakeSCM().issues[3]
    draft = github._draft(draft_json()) if existing else None
    monkeypatch.setattr(github, "find_draft", lambda branch: draft)
    def api(path, method, data):
        assert method == ("PATCH" if existing else "POST")
        assert path == ("repos/owner/repo/pulls/7" if existing else "repos/owner/repo/pulls")
        assert data["body"] == draft_json()["body"]
        if not existing:
            assert data["draft"] is True
        return draft_json()
    monkeypatch.setattr(github, "_api", api)
    assert github.publish(issue, "main", "factory/issue-3", "reviewed", draft_json()["body"]).number == 7


def test_publish_rechecks_ready_for_review_before_update(github, monkeypatch):
    monkeypatch.setattr(github, "find_draft", lambda branch: github._draft(draft_json(draft=False)))
    with pytest.raises(StageBlocked, match="does not match"):
        github.publish(FakeSCM().issues[3], "main", "factory/issue-3", "reviewed", "body")


def test_provider_errors_do_not_persist_output_or_credentials(github, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 1, "sentinel", "sentinel"))
    with pytest.raises(StageBlocked) as error:
        github.get_issue(3)
    assert "sentinel" not in str(error.value)


def test_bundle_staging_contains_reviewed_commit_without_pushing(github, monkeypatch, tmp_path):
    from oh_factory.scm import git
    scm = FakeSCM()
    workspace = tmp_path / "workspace"
    scm.checkout(workspace, "main", "factory/issue-3")
    sha = git(workspace, "rev-parse", "HEAD")
    called = []
    def local_git(path, *args, env):
        if args[0] == "push":
            called.append(args)
            assert path != workspace
            assert git(path, "rev-parse", "FETCH_HEAD") == sha
            return ""
        return git(path, *args, env=env)
    monkeypatch.setattr("oh_factory.scm.git", local_git)
    monkeypatch.setattr(github, "_push", local_git)
    github.push(workspace, "factory/issue-3", sha, None)
    assert len(called) == 1


def test_missing_gh_is_an_actionable_block(github, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("gh")
    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(StageBlocked, match="check gh"):
        github.get_issue(3)


def test_merge_evidence_comes_from_pull_request_not_issue_state(github, monkeypatch):
    monkeypatch.setattr(github, "_api", lambda *a, **kw: [[draft_json(
        state="closed", draft=False, merged_at="2026-12-10T00:00:00Z")]])
    assert github.find_draft("factory/issue-3").merged
    monkeypatch.setattr(github, "_api", lambda *a, **kw: [[draft_json(state="closed")]])
    assert not github.find_draft("factory/issue-3").merged


def test_child_issue_creation_and_marker_reconciliation(github, monkeypatch):
    calls = []
    def api(path, method="GET", data=None, **kwargs):
        calls.append((path, method, data))
        if method == "POST":
            assert data == {"title": "Child", "body": "checks\n<!-- marker -->"}
            assert "labels" not in data
            return issue_json(title=data["title"], body=data["body"], labels=[])
        assert kwargs["pages"]
        return [[issue_json(body="<!-- marker -->"), issue_json(4, body="unrelated")]]
    monkeypatch.setattr(github, "_api", api)
    assert github.create_issue("Child", "checks\n<!-- marker -->").labels == ()
    assert github.find_issue("<!-- marker -->").number == 3
    assert calls[1][0] == "repos/owner/repo/issues?state=all&per_page=100"
    monkeypatch.setattr(github, "_api", lambda *a, **kw: [[issue_json(body="marker"), issue_json(4, body="marker")]])
    with pytest.raises(StageBlocked, match="multiple issues"):
        github.find_issue("marker")


@pytest.mark.parametrize("exit_code,stderr,code", [
    (4, "sentinel", "SCMAuthRequired"),
    (1, "Bad credentials (HTTP 401) sentinel", "SCMAuthRequired"),
    (1, "Forbidden (HTTP 403) sentinel", "SCMAuthRequired"),
    (1, "API rate limit exceeded (HTTP 403) sentinel", "SCMFailed"),
    (1, "secondary rate-limit (HTTP 403)", "SCMFailed"),
    (1, "Not found (HTTP 404)", "SCMFailed"),
    (1, "Server error (HTTP 503)", "SCMFailed"),
    (1, "connectivity sentinel", "SCMFailed"),
])
def test_access_classification_never_persists_provider_output(github, monkeypatch, exit_code, stderr, code):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, exit_code, "sentinel", stderr))
    with pytest.raises(StageBlocked) as error:
        github.get_issue(3)
    assert error.value.code == code
    assert "sentinel" not in str(error.value) and stderr not in str(error.value)


@pytest.mark.parametrize("stderr,code", [("remote: HTTP 403 sentinel", "SCMAuthRequired"),
                                         ("fatal: Authentication failed sentinel", "SCMAuthRequired"),
                                         ("non-fast-forward sentinel", "GitFailed")])
def test_authenticated_push_classifies_access_only(github, monkeypatch, tmp_path, stderr, code):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", stderr))
    with pytest.raises(StageBlocked) as error:
        github._push(tmp_path, "push", "never-contact-a-provider", env=github._git_env())
    assert error.value.code == code and "sentinel" not in str(error.value)
@pytest.mark.parametrize("outcome,code", [
    ("validation", "MirrorCreateRejected"),
    ("timeout", "MirrorCreateUncertain"),
    ("unknown-exit", "MirrorCreateUncertain"),
])
def test_mirror_create_classifies_provider_outcome(github, monkeypatch, outcome, code):
    def run(command, **kwargs):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, 120)
        if outcome == "validation":
            assert "--include" in command
            return subprocess.CompletedProcess(command, 1, 'HTTP/2.0 422 Unprocessable Entity\r\n\r\n{}', '')
        return subprocess.CompletedProcess(command, 1, "", "untrusted sentinel (HTTP 422)")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(StageBlocked) as error:
        github.create_issue("Child", "Acceptance checks")
    assert error.value.code == code
    assert "sentinel" not in str(error.value)
