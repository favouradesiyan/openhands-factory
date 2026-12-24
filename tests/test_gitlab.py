"""GitLab wire formats and orchestration: fakes only, no provider APIs or pushes."""

import base64
import io
import json
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from oh_factory._vendor import gitlab as upstream
from oh_factory.config import FactoryConfig, load_config
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.gitlab import GitLab
from oh_factory.scm import git
from oh_factory.state import StateStore
from test_delivery import delivery  # noqa: F401 -- shared credential-free fixture

API = "https://gitlab.example/prefix/api/v4"
REPO = "group/team/repo"
BRANCH = "factory/issue-3"
SOURCE = "https://gitlab.example/prefix/group/team/repo/-/issues/3"
BODY = f"<!-- oh-factory issue: {SOURCE} -->\nCloses {SOURCE}"
PROJECT = {"id": 42, "path_with_namespace": REPO,
           "web_url": "https://gitlab.example/prefix/group/team/repo",
           "http_url_to_repo": "https://gitlab.example/prefix/group/team/repo.git"}


def issue_json(**extra):
    return {"iid": 3, "title": "Title", "description": "Body", "web_url": SOURCE,
            "labels": ["factory:ready"], "state": "opened", "issue_type": "issue", "project_id": 42, **extra}


def draft_json(**extra):
    return {"iid": 7, "web_url": "https://gitlab.example/prefix/group/team/repo/-/merge_requests/7",
            "target_project_id": 42, "source_project_id": 42, "target_branch": "main",
            "source_branch": BRANCH, "sha": "reviewed", "description": BODY,
            "draft": True, "state": "opened", **extra}


def verified_checkout(adapter, checkout):
    """Trusted local fixture equivalent of the adapter's numeric base check."""
    def run(workspace, base, branch):
        checkout(workspace, base, branch)
        return {"destination": adapter.canonical_repo, "base": base,
                "sha": git(workspace, "rev-parse", "HEAD")}
    return run


@pytest.fixture
def gitlab():
    adapter = GitLab(REPO, "PUBLISHER_SECRET", API,
                     env={"PUBLISHER_SECRET": "sentinel", "ALIAS": "sentinel", "GITLAB_TOKEN": "other"})
    adapter._project_data = PROJECT
    return adapter


@pytest.fixture
def authorized(gitlab, monkeypatch):
    """Explicit token boundary; test_gitlab_project_token.py and test_exact_draft.py cover the real check."""
    monkeypatch.setattr(gitlab, "require_safe_publication", lambda: None)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class Trace(Response):
    """A complete close-delimited 200, with the fields the trace reader checks."""
    status, chunked, length = 200, False, None

    def __init__(self, body):
        super().__init__(body)
        self.headers = Message()

    def read(self, size=-1):
        assert size == 8192  # Plain-text logs must never be read wholesale.
        return super().read(size)


def test_upstream_transport_url_encoding_pagination_and_credentials(gitlab, monkeypatch):
    calls = []
    class Opener:
        def open(self, req, timeout):
            calls.append(req)
            assert timeout == 30
            assert req.get_header("Private-token") == "sentinel"
            query = parse_qs(urlsplit(req.full_url).query)
            data = [issue_json()] * 100 if query["page"] == ["1"] else [issue_json(iid=4)]
            return Response(json.dumps(data).encode())
    monkeypatch.setattr(upstream.urllib.request, "build_opener", lambda *a: Opener())
    assert [i.number for i in gitlab.eligible_issues("factory:ready")][-1] == 4
    assert len(calls) == 2
    assert calls[0].full_url.startswith(API + "/projects/42/issues?")
    assert parse_qs(urlsplit(calls[0].full_url).query)["labels"] == ["factory:ready"]
    assert "sentinel" not in gitlab.agent_env.values()
    assert "GITLAB_TOKEN" not in gitlab.agent_env


def test_job_trace_uses_hardened_transport_with_bounded_redacted_tail(gitlab, monkeypatch):
    from oh_factory.feedback import DIAGNOSTIC_LIMIT

    class Opener:
        def open(self, req, timeout):
            assert req.full_url == API + "/projects/42/jobs/9/trace"
            assert req.get_method() == "GET" and req.get_header("Private-token") == "sentinel"
            assert timeout == 30
            return Trace(b"setup\n" * DIAGNOSTIC_LIMIT + b"\xff\nAssertionError: broken sentinel\n")
    monkeypatch.setattr(upstream.urllib.request, "build_opener", lambda *a: Opener())
    log = gitlab._job_trace(9)
    assert len(log) <= DIAGNOSTIC_LIMIT and log.startswith("[truncated;")
    assert log.endswith("AssertionError: broken [REDACTED]\n") and "sentinel" not in log


@pytest.mark.parametrize("status", [403, 404, 500])
def test_trace_errors_remain_retryable_and_do_not_expose_credentials(gitlab, monkeypatch, status):
    class Opener:
        def open(self, req, timeout):
            raise urllib.error.HTTPError(req.full_url, status, "sentinel", {}, io.BytesIO(b"sentinel"))
    monkeypatch.setattr(upstream.urllib.request, "build_opener", lambda *a: Opener())
    with pytest.raises(StageBlocked) as error:
        gitlab._job_trace(9)
    assert error.value.code == ("SCMAuthRequired" if status == 403 else "SCMFailed")
    assert "sentinel" not in str(error.value)


@pytest.mark.parametrize("target", ["https://evil.example/collect", "http://gitlab.example/collect",
                                     "https://gitlab.example:444/collect", "https://user@gitlab.example/collect"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_rejected_before_credentials_leave_origin(monkeypatch, target, status):
    calls = []
    class FakeHTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            calls.append(req)
            headers = Message()
            headers["Location"] = target
            response = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, status)
            response.msg = "Found"
            return response
    class FakeHTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            pytest.fail("redirect forwarded publisher credentials to HTTP")
    opener = urllib.request.build_opener(upstream._OriginRedirect(), FakeHTTPS(), FakeHTTP())
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    with pytest.raises(ValueError, match="configured HTTPS origin"):
        upstream._request(API + "/projects/42", headers={"PRIVATE-TOKEN": "sentinel"})
    assert len(calls) == 1
    assert calls[0].get_header("Private-token") == "sentinel"


def test_same_origin_redirect_still_works(monkeypatch):
    calls = []
    class FakeHTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            calls.append(req)
            headers = Message()
            headers["Location"] = "https://gitlab.example/moved"
            response = urllib.response.addinfourl(
                io.BytesIO(b'{"ok": true}' if len(calls) == 2 else b''), headers, req.full_url,
                200 if len(calls) == 2 else 302)
            response.msg = "OK" if len(calls) == 2 else "Found"
            return response
    opener = urllib.request.build_opener(upstream._OriginRedirect(), FakeHTTPS())
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    assert upstream._request(API, headers={"PRIVATE-TOKEN": "sentinel"}) == {"ok": True}
    assert len(calls) == 2 and all(r.get_header("Private-token") == "sentinel" for r in calls)


@pytest.mark.parametrize("url", ["https://other.example/group/repo.git", "http://gitlab.example/repo.git",
                                 "https://oauth2:sentinel@gitlab.example/repo.git",
                                 "ssh://git@gitlab.example/repo.git", "https://gitlab.example:444/repo.git",
                                 "https://gitlab.example/repo.git?token=sentinel",
                                 "https://gitlab.example:sentinel/repo.git", "https://[sentinel/repo.git"])
@pytest.mark.parametrize("operation", ["checkout", "push"])
def test_unsafe_clone_urls_block_before_git(gitlab, monkeypatch, tmp_path, url, operation):
    gitlab._project_data = None
    monkeypatch.setattr(gitlab, "_api", lambda *a, **kw: {**PROJECT, "http_url_to_repo": url})
    def forbidden(*a, **kw):
        pytest.fail("must reject clone URL before invoking Git")
    monkeypatch.setattr("oh_factory.scm.git", forbidden)
    monkeypatch.setattr(gitlab, "require_safe_publication", lambda: None)
    monkeypatch.setattr(gitlab, "remote_head", lambda _: "reviewed")
    with pytest.raises(StageBlocked, match="configured instance origin"):
        if operation == "checkout":
            gitlab.checkout(tmp_path / "checkout", "main", BRANCH)
        else:
            gitlab.push(tmp_path, BRANCH, "reviewed", None)


def test_checkout_scopes_credentials_and_disables_git_redirects(gitlab, monkeypatch, tmp_path):
    monkeypatch.setattr(gitlab, "remote_head", lambda _: "reviewed")
    monkeypatch.setattr("oh_factory.gitlab.git", lambda *a, **kw: "reviewed")
    monkeypatch.setattr(gitlab, "_api", lambda *a, **kw: PROJECT)
    calls = []
    monkeypatch.setattr("oh_factory.scm.git", lambda path, *args, env: calls.append((args, env)))
    gitlab.checkout(tmp_path / "checkout", "main", BRANCH)
    for args, env in calls:
        if args[0] == "fetch":
            assert env["GIT_CONFIG_KEY_0"] == "http.https://gitlab.example/.extraheader"
            assert env["GIT_CONFIG_VALUE_0"] == "AUTHORIZATION: basic " + base64.b64encode(b"oauth2:sentinel").decode()
            assert env["GIT_CONFIG_KEY_1"] == "http.followRedirects"
            assert env["GIT_CONFIG_VALUE_1"] == "false"
        else:
            assert "GIT_CONFIG_VALUE_0" not in env and "sentinel" not in env.values()
    assert calls[1][0] == ("remote", "add", "origin", PROJECT["http_url_to_repo"])


def test_numeric_project_id_and_exact_branch_match(monkeypatch):
    adapter = GitLab("42", "TOKEN", API, env={"TOKEN": "sentinel"})
    adapter._project_data = PROJECT
    calls = []
    def api(path, **kwargs):
        calls.append(path)
        return [{"name": BRANCH + "0", "commit": {"id": "other"}}]
    monkeypatch.setattr(adapter, "_api", api)
    assert adapter.remote_head(BRANCH) is None
    assert calls == ["/projects/42/repository/branches"]


def test_get_issue_and_intake_exclude_other_work_item_types(gitlab, monkeypatch):
    monkeypatch.setattr(gitlab, "_api", lambda *a, **kw: [issue_json(), issue_json(issue_type="task")])
    assert [i.number for i in gitlab.eligible_issues("factory:ready")] == [3]
    monkeypatch.setattr(gitlab, "_api", lambda *a, **kw: issue_json(issue_type="task"))
    with pytest.raises(StageBlocked, match="through the tracker"):
        gitlab.get_issue(3)


def test_tracker_marker_reconciliation_and_unlabeled_creation(gitlab, monkeypatch):
    marker = "<!-- oh-factory finding: verified -->"

    def api(path, method="GET", data=None, **kwargs):
        assert path.endswith("/issues")
        if method == "POST":
            assert data == {"title": "Fix addition", "description": marker}
            return issue_json(description=marker, labels=[])
        assert kwargs == {"params": {"scope": "all", "issue_type": "issue"}, "pages": True}
        return [issue_json(description=marker, issue_type="task"),
                issue_json(description=marker, labels=[])]

    monkeypatch.setattr(gitlab, "_api", api)
    assert gitlab.find_issue(marker).number == 3
    assert not gitlab.create_issue("Fix addition", marker).labels


@pytest.mark.parametrize("existing", [False, True])
def test_publish_creates_or_updates_one_linked_draft(gitlab, authorized, monkeypatch, existing):
    gitlab._project_data = PROJECT
    monkeypatch.setattr(gitlab, "find_draft", lambda branch: gitlab._draft(draft_json()) if existing else None)
    def api(path, method, data):
        assert method == ("PUT" if existing else "POST")
        assert path.endswith("/merge_requests/7" if existing else "/merge_requests")
        assert data["description"] == BODY
        if not existing:
            assert data["title"] == "Draft: Title" and data["target_branch"] == "main"
        return draft_json()
    monkeypatch.setattr(gitlab, "_api", api)
    assert gitlab.publish(gitlab._issue(issue_json()), "main", BRANCH, "reviewed", BODY).number == 7


@pytest.mark.parametrize("ready_sha,error", [("reviewed", None), ("other", "HeadMismatch"),
                                           (None, "MRNotReady")])
def test_publish_rereads_null_creation_sha_with_bounded_retries(gitlab, authorized, monkeypatch, ready_sha, error):
    gitlab._project_data = PROJECT
    monkeypatch.setattr(gitlab, "find_draft", lambda branch: None)
    waits, calls = [], []
    monkeypatch.setattr("oh_factory.gitlab.time.sleep", waits.append)
    def api(path, method="GET", data=None, **kw):
        calls.append((method, path))
        return draft_json(sha=None if method == "POST" else ready_sha)
    monkeypatch.setattr(gitlab, "_api", api)
    if error:
        with pytest.raises(StageBlocked) as exc:
            gitlab.publish(gitlab._issue(issue_json()), "main", BRANCH, "reviewed", BODY)
        assert exc.value.code == error
    else:
        assert gitlab.publish(gitlab._issue(issue_json()), "main", BRANCH, "reviewed", BODY).sha == "reviewed"
    assert calls[0] == ("POST", gitlab._path("merge_requests"))
    assert calls[1:] == [("GET", gitlab._path("merge_requests/7"))] * (3 if ready_sha is None else 1)
    assert len(waits) == len(calls) - 1


def test_find_draft_rereads_unprepared_mr_for_restart_reconciliation(gitlab, monkeypatch):
    gitlab._project_data = PROJECT
    reads = []
    monkeypatch.setattr("oh_factory.gitlab.time.sleep", lambda seconds: None)
    def api(path, **kw):
        if kw.get("pages"):
            return [{"iid": 7}]
        reads.append(path)
        return draft_json(sha=None if len(reads) == 1 else "reviewed")
    monkeypatch.setattr(gitlab, "_api", api)
    assert gitlab.find_draft(BRANCH).sha == "reviewed"
    assert reads == [gitlab._path("merge_requests/7")] * 2


def test_prepared_mr_still_requires_draft_ownership(gitlab, authorized, monkeypatch):
    gitlab._project_data = PROJECT
    monkeypatch.setattr(gitlab, "find_draft", lambda branch: None)
    monkeypatch.setattr("oh_factory.gitlab.time.sleep", lambda seconds: None)
    monkeypatch.setattr(gitlab, "_api", lambda path, method="GET", data=None:
                        draft_json(sha=None) if method == "POST" else draft_json(draft=False))
    with pytest.raises(StageBlocked) as exc:
        gitlab.publish(gitlab._issue(issue_json()), "main", BRANCH, "reviewed", BODY)
    assert exc.value.code == "DraftMismatch"


def test_gitlab_merged_state_satisfies_shared_dependency_gate(gitlab):
    from oh_factory.scm import merged_delivery
    gitlab._project_data = PROJECT
    draft = gitlab._draft(draft_json(state="merged", draft=False))
    assert merged_delivery(draft, REPO, "main", BRANCH, gitlab._issue(issue_json()), "reviewed")


@pytest.mark.parametrize("length", [247, 248, 249, 255])
def test_publish_reserves_draft_prefix_within_title_limit(gitlab, authorized, monkeypatch, length):
    gitlab._project_data = PROJECT
    monkeypatch.setattr(gitlab, "find_draft", lambda branch: None)
    title = "é" * length
    def api(path, method, data):
        assert path.endswith("/merge_requests") and method == "POST"
        assert len(data["title"]) <= 255
        assert data["title"] == "Draft: " + title[:248]
        assert data["description"] == BODY
        return draft_json(title=data["title"])
    monkeypatch.setattr(gitlab, "_api", api)
    issue = gitlab._issue(issue_json(title=title))
    assert gitlab.publish(issue, "main", BRANCH, "reviewed", BODY).number == 7


@pytest.mark.parametrize("extra", [{"draft": False}, {"state": "merged"}, {"sha": "stale"},
                                   {"source_project_id": 99}, {"target_project_id": 99},
                                   {"description": "foreign"}, {"target_branch": "other"}])
def test_publication_refuses_mismatched_existing_mr(gitlab, authorized, monkeypatch, extra):
    gitlab._project_data = PROJECT
    monkeypatch.setattr(gitlab, "find_draft", lambda branch: gitlab._draft(draft_json(**extra)))
    monkeypatch.setattr(gitlab, "_api", lambda *a, **kw: pytest.fail("must not write"))
    with pytest.raises(StageBlocked):
        gitlab.publish(gitlab._issue(issue_json()), "main", BRANCH, "reviewed", BODY)


def test_find_draft_reads_all_states_and_full_mr_and_rejects_ambiguity(gitlab, monkeypatch):
    gitlab._project_data = PROJECT
    def api(path, **kwargs):
        if kwargs.get("pages"):
            assert kwargs["params"] == {"state": "all", "scope": "all", "source_branch": BRANCH}
            return [{"iid": 7}]
        assert path.endswith("/merge_requests/7")
        return draft_json()
    monkeypatch.setattr(gitlab, "_api", api)
    assert gitlab.find_draft(BRANCH).sha == "reviewed"
    monkeypatch.setattr(gitlab, "_api", lambda *a, **kw: [{"iid": 7}, {"iid": 8}])
    with pytest.raises(StageBlocked, match="multiple MRs"):
        gitlab.find_draft(BRANCH)


@pytest.mark.parametrize("code,expected", [(401, "SCMAuthRequired"), (403, "SCMAuthRequired"),
                                          (404, "SCMFailed"), (500, "SCMFailed")])
def test_safe_actionable_http_errors(gitlab, monkeypatch, code, expected):
    def request(*a, **kw):
        raise urllib.error.HTTPError("https://sentinel", code, "sentinel", {}, io.BytesIO(b"sentinel"))
    monkeypatch.setattr(gitlab.transport, "request", request)
    with pytest.raises(StageBlocked) as exc:
        gitlab.get_issue(3)
    assert exc.value.code == expected and "sentinel" not in str(exc.value)


def test_ci_discussions_and_replies_use_pinned_transport(gitlab, monkeypatch):
    calls = []
    def api(path, method="GET", data=None, **kwargs):
        calls.append((path, method, data, kwargs))
        return [{"id": 12, "sha": "reviewed", "status": "success"}]
    monkeypatch.setattr(gitlab, "_api", api)
    assert gitlab.pipelines(7)[0]["sha"] == "reviewed"
    gitlab.discussions(7)
    gitlab.discussions(3, "issues")
    gitlab.add_discussion(7, "hello")
    gitlab.add_discussion(7, "reply", discussion_id="a/b")
    assert [c[0].rsplit("/projects/42/", 1)[-1] for c in calls] == [
        "merge_requests/7/pipelines", "merge_requests/7/discussions", "issues/3/discussions",
        "merge_requests/7/discussions", "merge_requests/7/discussions/a%2Fb/notes"]
    assert all(c[3]["pages"] for c in calls[:3])
    assert calls[-1][1:3] == ("POST", {"body": "reply"})


def item_json(iid=5, kind="Epic", namespace="group", project=None, **extra):
    return {"id": f"gid://gitlab/WorkItem/{iid}", "iid": str(iid), "title": "Work", "description": "Spec",
            "webUrl": f"https://gitlab.example/{namespace}/-/work_items/{iid}", "state": "OPEN",
            "workItemType": {"name": kind}, "namespace": {"fullPath": namespace},
            "project": {"fullPath": project} if project else None, "widgets": [], **extra}


def graphql(monkeypatch, replies, check=None):
    def request(url, method, body, headers):
        assert url == "https://gitlab.example/prefix/api/graphql" and method == "POST"
        assert headers == {"PRIVATE-TOKEN": "sentinel"}
        if check:
            check(body)
        return replies.pop(0)
    monkeypatch.setattr("oh_factory.gitlab._request", request)


def envelope(item):
    return {"data": {"namespace": {"workItem": item}}}


def hierarchy(nodes, more=False, cursor=None):
    return [{"children": {"nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": cursor}}}]


def test_epic_children_paginate_preserving_project_namespace(gitlab, monkeypatch):
    replies = [envelope(item_json(widgets=hierarchy([item_json(3, "Issue", REPO, REPO)], True, "next"))),
               envelope(item_json(widgets=hierarchy([item_json(3, "Issue", "group/other", "group/other")])))]
    variables = []
    graphql(monkeypatch, replies, lambda body: variables.append(body["variables"]))
    children = gitlab.children("group", 5)
    assert [(i.number, i.project) for i in children] == [(3, REPO), (3, "group/other")]
    assert [v["after"] for v in variables] == [None, "next"]
    assert all(v["namespace"] == "group" for v in variables)


def test_work_item_parent_and_task_without_children(gitlab, monkeypatch):
    graphql(monkeypatch, [envelope(item_json(kind="Task", widgets=[{"parent": {"id": "parent-gid"}}])),
                          envelope(item_json(kind="Task", widgets=hierarchy([])))])
    assert gitlab.get_work_item(REPO, 5).parent_id == "parent-gid"
    assert gitlab.children(REPO, 5) == []


@pytest.mark.parametrize("reply,code,message", [
    (envelope(item_json(widgets=[{}])), "UnsupportedWorkItems", "hierarchy widget"),
    ({"errors": [{"message": "sentinel", "extensions": {"code": "undefinedField"}}]},
     "UnsupportedWorkItems", "upgrade the instance"),
    ({"errors": [{"message": "sentinel", "extensions": {"code": "accessDenied"}}]},
     "WorkItemQueryFailed", "permissions"),
    ({"data": {"namespace": None}}, "WorkItemNotFound", "namespace-local IID"),
    (envelope(item_json(widgets=hierarchy([], True, None))), "WorkItemQueryFailed", "pagination"),
])
def test_work_item_capability_errors_are_explicit_fixtures(gitlab, monkeypatch, reply, code, message):
    graphql(monkeypatch, [reply])
    with pytest.raises(StageBlocked, match=message) as exc:
        gitlab.children("group", 5)
    assert exc.value.code == code and "sentinel" not in str(exc.value)


@pytest.mark.parametrize("repo", ["42", "group/project", "group/team/project"])
def test_gitlab_config_supports_project_identifiers(tmp_path, repo):
    cfg = load_config(Path(__file__).parents[1] / "examples/gitlab.toml")
    raw = cfg.model_dump()
    raw["projects"]["sandbox"]["repo"] = repo
    assert FactoryConfig.model_validate(raw).projects["sandbox"].repo == repo


@pytest.mark.parametrize("field,value", [("repo", "https://gitlab.example/group/repo"), ("repo", "group/../repo"),
    ("repo", "0"), ("gitlab_api_url", "http://gitlab.example/api/v4"),
    ("gitlab_api_url", "https://token@gitlab.example/api/v4"),
    ("gitlab_api_url", "https://gitlab.example/api/v4?token=secret"),
    ("gitlab_api_url", "https://gitlab.example/not-an-api")])
def test_invalid_gitlab_config(field, value):
    raw = load_config(Path(__file__).parents[1] / "examples/gitlab.toml").model_dump()
    raw["projects"]["sandbox"][field] = value
    with pytest.raises(ValidationError):
        FactoryConfig.model_validate(raw)


def test_delivery_constructs_gitlab_adapter(delivery, monkeypatch):
    from oh_factory.delivery import Delivery
    cfg, store, scm, agents, _ = delivery
    cfg.projects["demo"].scm = "gitlab"
    monkeypatch.setenv("PUBLISHER_SECRET", "sentinel")
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    monkeypatch.setattr(GitLab, "_project", lambda self: PROJECT)
    assert isinstance(Delivery(c, "demo").scm, GitLab)
    assert c.scm("demo") is Delivery(c, "demo").scm
    assert "sentinel" not in c.agent_env.values()


def test_gitlab_enabled_delivery_blocks_before_checkout_or_agent_work(delivery, monkeypatch):
    cfg, store, local, agents, _ = delivery
    p = cfg.projects["demo"]
    p.scm, p.repo, p.gitlab_api_url, p.publication = "gitlab", REPO, API, "enabled"
    adapter = GitLab(REPO, "TOKEN", API, env={"TOKEN": "sentinel"})
    adapter._project_data = PROJECT
    monkeypatch.setattr(adapter, "_api", lambda *a, **kw: issue_json())
    monkeypatch.setattr(adapter, "checkout", lambda *a: pytest.fail("checkout must not start"))
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    result = c.submit("demo", 3, adapter)
    assert result["status"] == "blocked"
    assert result["error_code"] == "GitLabPublicationUnverified"
    assert result["destination"] == API + "/projects/42"
    assert agents.calls == [] and local.pushes == 0


def test_gitlab_mixed_sdk_acp_and_internal_api_isolates_publisher(delivery, monkeypatch, acp_log):
    from conftest import StubConversation, fixture_command
    from oh_factory.config import AcpProfile
    from oh_factory.executors import AcpExecutor, ApiExecutor

    cfg, store, local, _, _ = delivery
    cfg.projects["demo"].scm = "gitlab"
    cfg.projects["demo"].checks = ['test "$(cat answer.txt)" = 42 && test -z "$GITLAB_TOKEN$GL_TOKEN$PUBLISHER_SECRET$ALIAS"']
    cfg.profiles["implementer"] = AcpProfile(
        kind="acp", provider="codex", model="fixture-implementation-model",
        command=fixture_command("--delivery"), prompt_timeout=10)
    for role in ("planner", "plan_reviewer", "diff_reviewer"):
        cfg.profiles[role].base_url = "https://internal.example/v1"
    for key in ("GITLAB_TOKEN", "GL_TOKEN", "PUBLISHER_SECRET", "ALIAS"):
        monkeypatch.setenv(key, "publisher-sentinel")
    def factory(name, profile, env):
        assert "publisher-sentinel" not in env.values()
        if isinstance(profile, AcpProfile):
            return AcpExecutor(name, profile, env=env)
        def conversation(**kwargs):
            return StubConversation(**kwargs, reply="Spec" if name == "planner" else "VERDICT: APPROVE")
        return ApiExecutor(name, profile, env=env, conversation_factory=conversation)
    c = Coordinator(cfg, store, factory, skip_preflight=True)
    adapter = GitLab("owner/repo", "PUBLISHER_SECRET", API, c.publisher_env, c.agent_env)
    adapter._project_data = PROJECT
    monkeypatch.setattr(adapter, "checkout", verified_checkout(adapter, local.checkout))
    monkeypatch.setattr(adapter, "_api", lambda *a, **kw: issue_json())
    result = c.submit("demo", 3, adapter)
    assert result["status"] == "dry-run", result
    assert result["checks"]["status"] == "passed"
    assert len([e for e in acp_log() if e.get("method") == "session/prompt"]) == 1
    assert all(not e["publisher_present"] for e in acp_log() if "publisher_present" in e)
    assert any(r.model == "fixture-implementation-model" for r in store.stages(result["job_id"]))


def test_gitlab_direct_push_blocks_before_bundle_or_git(gitlab, monkeypatch, tmp_path):
    monkeypatch.setattr(gitlab, "_api", lambda *a, **kw: None)
    monkeypatch.setattr("oh_factory.scm.git", lambda *a, **kw: pytest.fail("Git must not execute"))
    with pytest.raises(StageBlocked) as exc:
        gitlab.push(tmp_path, BRANCH, "reviewed", None)
    assert exc.value.code == "GitLabPublicationUnverified"


@pytest.mark.parametrize("url", ["http://gitlab.example/api/v4", "https://sentinel@gitlab.example/api/v4",
                                 "https://gitlab.example:sentinel/api/v4"])
def test_direct_adapter_rejects_invalid_api_root_without_credentials(url):
    with pytest.raises(StageBlocked, match="credential-free HTTPS") as exc:
        GitLab(REPO, "TOKEN", url, env={})
    assert exc.value.code == "SCMConfigInvalid" and "sentinel" not in str(exc.value)


@pytest.mark.parametrize('selected', ['numeric', 'path'])
def test_duplicate_resolved_gitlab_aliases_block_admission(tmp_path, monkeypatch, selected):
    from oh_factory.delivery import Delivery
    cfg = load_config(Path(__file__).parents[1] / 'examples/gitlab.toml')
    project = cfg.projects.pop('sandbox')
    project.gitlab_api_url = API
    cfg.projects['numeric'] = project.model_copy(deep=True, update={'repo': '42'})
    cfg.projects['path'] = project.model_copy(deep=True, update={'repo': REPO})
    monkeypatch.setattr(GitLab, '_project', lambda self: PROJECT)
    store = StateStore(tmp_path / 'state.db')
    try:
        c = Coordinator(cfg, store, env={project.token_env: 'fixture-only'})
        with pytest.raises(StageBlocked) as exc:
            Delivery(c, selected)
        assert exc.value.code == 'RepoMappingMissing'
    finally:
        store.close()


def test_gitlab_feature_membership_survives_configured_alias_change(tmp_path, monkeypatch):
    from oh_factory.delivery import Delivery
    from oh_factory.feature import FeatureFactory
    cfg = load_config(Path(__file__).parents[1] / 'examples/gitlab.toml')
    project = cfg.projects.pop('sandbox')
    project.repo, project.gitlab_api_url = '42', API
    project.feature.approval = 'approved-spec'
    cfg.projects['demo'] = project
    monkeypatch.setattr(GitLab, '_project', lambda self: PROJECT)
    monkeypatch.setattr(GitLab, 'get_issue', lambda self, number: self._issue(issue_json()))
    db = tmp_path / 'state.db'
    store = StateStore(db)
    c = Coordinator(cfg, store, env={project.token_env: 'fixture-only'})
    imported = FeatureFactory(c).import_spec('f', {'project': 'demo', 'approved': False,
                                                'tasks': [{'key': 'a', 'repo': '42', 'issue': 3}]})
    assert imported['tasks']['a']['identity'] == f'gitlab:{API}/projects/42#3'
    store.close()
    project.repo = REPO
    store = StateStore(db)
    try:
        restarted = Coordinator(cfg, store, env={project.token_env: 'fixture-only'})
        with pytest.raises(StageBlocked) as exc:
            Delivery(restarted, 'demo')._admit(GitLab._issue(issue_json()))
        assert exc.value.code == 'ApprovalRequired'
    finally:
        store.close()


def test_gitlab_identities_include_normalized_instance(tmp_path, monkeypatch):
    cfg = load_config(Path(__file__).parents[1] / 'examples/gitlab.toml')
    project = cfg.projects.pop('sandbox')
    project.repo = '42'
    cfg.projects['a'] = project.model_copy(deep=True, update={'gitlab_api_url': 'https://ONE.example:443/api/v4'})
    cfg.projects['b'] = project.model_copy(deep=True, update={'gitlab_api_url': 'https://two.example/api/v4'})
    cfg = FactoryConfig.model_validate(cfg.model_dump())
    monkeypatch.setattr(GitLab, '_project', lambda self: PROJECT)
    store = StateStore(tmp_path / 'state.db')
    try:
        c = Coordinator(cfg, store, env={project.token_env: 'fixture-only'})
        assert c.issue_identity('a', 3) == 'gitlab:https://one.example/api/v4/projects/42#3'
        assert c.issue_identity('b', 3) == 'gitlab:https://two.example/api/v4/projects/42#3'
    finally:
        store.close()


@pytest.fixture
def gitlab_feature(tmp_path, monkeypatch):
    from oh_factory.feature import FeatureFactory
    cfg = load_config(Path(__file__).parents[1] / 'examples/gitlab.toml')
    project = cfg.projects.pop('sandbox')
    project.repo, project.gitlab_api_url = '42', API
    project.feature.approval = 'approved-spec'
    cfg.projects['demo'] = project
    issues = {n: GitLab._issue(issue_json(iid=n, web_url=SOURCE.rsplit('/', 1)[0] + f'/{n}'))
              for n in (3, 4)}
    monkeypatch.setattr(GitLab, '_project', lambda self: PROJECT)
    monkeypatch.setattr(GitLab, 'get_issue', lambda self, n: issues[n])
    def merged(self, branch):
        n = int(branch.rsplit('-', 1)[-1])
        return self._draft(draft_json(state='merged', draft=False, source_branch=branch,
                                      description=f'<!-- oh-factory issue: {issues[n].url} -->'))
    monkeypatch.setattr(GitLab, 'find_draft', merged)
    store = StateStore(tmp_path / 'state.db')
    c = Coordinator(cfg, store, env={project.token_env: 'fixture-only'})
    yield cfg, store, issues, c, FeatureFactory(c)
    store.close()


def test_legacy_gitlab_membership_blocks_until_reconciled(gitlab_feature):
    from oh_factory.delivery import Delivery
    cfg, store, issues, c, factory = gitlab_feature
    graph = factory.import_spec('f', {'project': 'demo', 'approved': False,
                                      'tasks': [{'key': 'a', 'repo': '42', 'issue': 3}]})
    graph['tasks']['a']['identity'] = 'gitlab:42#3'
    with store.db:
        store.db.execute("DELETE FROM feature_members WHERE feature_id='f'")
    store.save_feature('f', graph)
    cfg.projects['demo'].repo = REPO
    with pytest.raises(StageBlocked) as exc:
        Delivery(c, 'demo')._admit(issues[3])
    assert exc.value.code == 'FeatureReconciliationRequired'


def test_gitlab_alias_dependencies_preserve_requirement_gates(gitlab_feature):
    from dataclasses import replace
    _, _, issues, _, factory = gitlab_feature
    graph = factory.import_spec('f', {'project': 'demo', 'approved': True, 'tasks': [
        {'key': 'a', 'repo': '42', 'issue': 3},
        {'key': 'b', 'repo': '42', 'issue': 4, 'depends_on': ['gitlab:42#3']},
    ]})
    assert graph['tasks']['b']['deps'] == ['a']
    issues[3] = replace(issues[3], title='New requirements')
    for ref in ('gitlab:42#3', f'gitlab:{REPO}#3'):
        with pytest.raises(StageBlocked) as exc:
            factory._merged(ref)
        assert exc.value.code == 'RequirementsChanged'
    with pytest.raises(StageBlocked) as exc:
        factory.admit('f', 'b', issues[4])
    assert exc.value.code == 'RequirementsChanged'


def test_gitlab_alias_dependencies_cannot_hide_cycles(gitlab_feature):
    *_, factory = gitlab_feature
    graph = factory.import_spec('f', {'project': 'demo', 'approved': True, 'tasks': [
        {'key': 'a', 'repo': '42', 'issue': 3, 'depends_on': [f'gitlab:{REPO}#4']},
        {'key': 'b', 'repo': '42', 'issue': 4, 'depends_on': ['gitlab:42#3']},
    ]})
    assert graph['status'] == 'blocked' and graph['error_code'] == 'DependencyCycle'


@pytest.mark.parametrize("configured,manifest", [("42", REPO), (REPO, "42"), ("42", f"{API}/projects/42")])
def test_gitlab_manifest_repo_aliases_retain_admission(gitlab_feature, configured, manifest):
    from oh_factory.delivery import Delivery
    cfg, _, issues, c, factory = gitlab_feature
    cfg.projects["demo"].repo = configured
    graph = factory.import_spec('f', {'project': 'demo', 'approved': False, 'tasks': [
        {'key': 'a', 'repo': manifest, 'issue': 3},
    ]})
    assert graph['status'] == 'pending'
    with pytest.raises(StageBlocked) as exc:
        Delivery(c, 'demo')._admit(issues[3])
    assert exc.value.code == 'ApprovalRequired'


def test_old_unregistered_alias_import_cannot_be_admitted_as_ordinary_issue(gitlab_feature):
    from oh_factory.delivery import Delivery
    _, store, issues, c, factory = gitlab_feature
    raw = {'project': 'demo', 'approved': False,
           'tasks': [{'key': 'a', 'repo': REPO, 'issue': 3}]}
    # Reproduce the persisted shape written before manifest aliases resolved.
    store.save_feature('old', {'feature_id': 'old', 'spec': raw, 'status': 'blocked',
                              'error_code': 'RepoMappingMissing', 'error': 'missing mapping',
                              'tasks': {'a': {**raw['tasks'][0], 'deps': []}}})
    with pytest.raises(StageBlocked) as exc:
        Delivery(c, 'demo')._admit(issues[3])
    assert exc.value.code == 'FeatureReconciliationRequired'


@pytest.fixture
def unprepared_delivery(delivery, monkeypatch):
    cfg, store, local, agents, _ = delivery
    p = cfg.projects["demo"]
    p.scm, p.repo, p.gitlab_api_url, p.publication = "gitlab", REPO, API, "enabled"
    p.feature.approval = "approved-spec"
    adapter = GitLab(REPO, "TOKEN", API, env={"TOKEN": "sentinel"})
    adapter._project_data = PROJECT
    monkeypatch.setattr(adapter, "checkout", verified_checkout(adapter, local.checkout))
    monkeypatch.setattr(adapter, "push", local.push)
    monkeypatch.setattr(adapter, "remote_head", local.remote_head)
    monkeypatch.setattr("oh_factory.gitlab.time.sleep", lambda _: None)
    state = {"record": None, "ready": False, "labels": ["factory:ready"], "writes": []}
    def api(path, method="GET", data=None, **kwargs):
        if path.endswith("/issues/3"):
            return issue_json(labels=state["labels"])
        if path.endswith(("/personal_access_tokens/self", "/access_tokens/91")):
            return {"id": 91, "user_id": 72, "active": True, "revoked": False, "expires_at": None,
                    "scopes": ["api", "write_repository"], "access_level": 40}
        if kwargs.get("pages"):
            return [{"iid": 7}] if state["record"] else []
        if method in ("POST", "PUT"):
            state["writes"].append(method)
            state["record"] = draft_json(description=data["description"], sha=local.remote)
        return {**state["record"], "sha": state["record"]["sha"] if state["ready"] else None}
    monkeypatch.setattr(adapter, "_api", api)
    monkeypatch.setattr(adapter, "eligible_issues", lambda label: [adapter.get_issue(3)])
    c = Coordinator(cfg, store, agents.factory, skip_preflight=True, scms={"demo": adapter})
    # Restore a previously reviewed/pushed record, without making a new GitLab push.
    p.publication = "dry-run"
    saved = c.submit("demo", 3)
    local.remote = saved["reviewed_sha"]
    state["record"] = draft_json(sha=local.remote)
    state["writes"] = ["POST"]  # Historical creation receipt, not a new API operation.
    saved.update(status="waiting", error_code="MRNotReady")
    store.save_delivery(saved["job_id"], saved)
    p.publication = "enabled"
    return cfg, store, adapter, agents, c, state


@pytest.mark.parametrize("legacy", [False, True])
def test_unprepared_publication_is_retried_without_rebuilding(unprepared_delivery, legacy):
    cfg, store, adapter, agents, c, state = unprepared_delivery
    waiting = c.submit("demo", 3)
    assert waiting["status"] == "waiting" and waiting["error_code"] == "MRNotReady"
    assert waiting["reviewed_sha"] == waiting["checks"]["sha"]
    if legacy:
        waiting["status"] = "blocked"
        waiting.pop("reviewed_sha")
        store.save_delivery(waiting["job_id"], waiting)
    before = list(agents.calls)
    state["ready"] = True
    restarted_store = StateStore(store.path)
    try:
        restarted = Coordinator(cfg, restarted_store, agents.factory, skip_preflight=True, scms={"demo": adapter})
        result = restarted.tick("demo")
        assert result["status"] == "published"
        assert result["reviewed_sha"] == waiting["checks"]["sha"]
        assert state["writes"] == ["POST", "PUT"]
        assert agents.calls == before
    finally:
        restarted_store.close()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("changed_sha", [False, True])
def test_unprepared_creation_requires_reviewed_sha_before_feature_completion(unprepared_delivery, legacy, changed_sha):
    from oh_factory.feature import FeatureFactory
    cfg, store, adapter, agents, c, state = unprepared_delivery
    factory = FeatureFactory(c)
    graph = factory.import_spec("f", {"project": "demo", "approved": True,
                                      "tasks": [{"key": "a", "repo": REPO, "issue": 3}]})
    waiting = c.submit("demo", 3)
    assert waiting["error_code"] == "MRNotReady"
    if legacy:
        waiting.pop("reviewed_sha", None)
        waiting["status"] = "blocked"
        store.save_delivery(waiting["job_id"], waiting)
        graph.update(status="blocked", error_code="MRNotReady", error="preparing")
        store.save_feature("f", graph)
    state["ready"] = True
    state["labels"] = []  # No new worker is eligible if the merged SHA is rejected.
    state["record"].update(state="merged", draft=False,
                            sha="unreviewed" if changed_sha else waiting["checks"]["sha"])
    restarted_store = StateStore(store.path)
    try:
        restarted = Coordinator(cfg, restarted_store, agents.factory, skip_preflight=True, scms={"demo": adapter})
        result = FeatureFactory(restarted).tick("f")
        assert (result["status"] == "completed") is not changed_sha
        assert (result["tasks"]["a"]["status"] == "merged") is not changed_sha
        assert len(agents.calls) == 4
    finally:
        restarted_store.close()


@pytest.mark.parametrize("invalid", ["missing", "incomplete", "rejected", "different-sha", "failed-checks"])
def test_legacy_merged_delivery_without_valid_evidence_blocks(unprepared_delivery, invalid):
    from oh_factory.feature import FeatureFactory
    _, store, _, _, c, state = unprepared_delivery
    saved = c.submit("demo", 3)
    saved.pop("reviewed_sha")
    if invalid == "missing":
        with store.db:
            store.db.execute("DELETE FROM stages WHERE job_id=? AND stage='diff_reviewer'", (saved["job_id"],))
    elif invalid in ("incomplete", "rejected", "different-sha"):
        field, value = {"incomplete": ("status", "blocked"),
                        "rejected": ("output", "VERDICT: REJECT"),
                        "different-sha": ("input_sha", "other")}[invalid]
        with store.db:
            store.db.execute(f"UPDATE stages SET {field}=? WHERE job_id=? AND stage='diff_reviewer'", (value, saved["job_id"]))
    else:
        saved["checks"]["status"] = "failed"
    store.save_delivery(saved["job_id"], saved)
    state["ready"] = True
    state["record"].update(state="merged", draft=False)
    with pytest.raises(StageBlocked) as exc:
        FeatureFactory(c)._merged(c.issue_identity("demo", 3))
    assert exc.value.code == "ReviewEvidenceMissing"


@pytest.mark.parametrize("operation", ["lookup", "create"])
@pytest.mark.parametrize("returned_project", [81, 82])
def test_mirror_address_and_response_use_verified_project(gitlab, monkeypatch, operation, returned_project):
    path = gitlab.transport.path(REPO, "").rstrip("/")
    gitlab._project_data = None
    marker = "<!-- oh-factory feature-task: abc -->"
    response = issue_json(project_id=returned_project, description=marker, labels=[])
    calls = []

    def request(method, route, params=None, **kwargs):
        calls.append((method, route))
        if route == path:
            # The old path now belongs to a different project on this instance.
            return {**PROJECT, "id": 81 if len(calls) == 1 else 82}
        assert route == "/projects/81/issues"
        return [response] if method == "GET" else response

    monkeypatch.setattr(gitlab.transport, "request", request)
    assert gitlab.canonical_repo == API + "/projects/81"

    def mirror():
        if operation == "lookup":
            return gitlab.find_issue(marker)
        return gitlab.create_issue("Title", marker)

    if returned_project == 81:
        assert mirror().number == 3
    else:
        with pytest.raises(StageBlocked):
            mirror()
    assert calls == [("GET", path), ("GET" if operation == "lookup" else "POST", "/projects/81/issues")]
