"""Credential-free coverage of the real pinned helper and factory read boundary."""
import io
import socket
import subprocess
import urllib.request
from email.message import Message
from http.client import BadStatusLine, IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.response import addinfourl

import pytest

from oh_factory._vendor import github_client
from oh_factory.errors import StageBlocked
from test_scm import github, issue_json
from test_feedback_scm import github_records, check, workflow, job, BOTS, ACTOR, HEAD_SHA, gh_draft as draft_json


@pytest.mark.parametrize("status,headers,body,code", [
    (401, {}, b"sentinel", "SCMAuthRequired"), (403, {}, b"sentinel", "SCMAuthRequired"),
    (403, {"X-RateLimit-Remaining": "0"}, b"sentinel", "SCMFailed"),
    (403, {"Retry-After": "2"}, b"sentinel", "SCMFailed"),
    (403, {}, b"API rate limit exceeded sentinel", "SCMFailed"),
    (403, {}, b"secondary rate-limit sentinel", "SCMFailed"),
    (429, {}, b"sentinel", "SCMFailed"), (404, {}, b"sentinel", "SCMFailed"),
    (503, {}, b"sentinel", "SCMFailed"),
])
def test_http_errors_are_sanitized_and_closed(github, github_router, status, headers, body, code):
    stream = io.BytesIO(body)
    error = HTTPError("https://api.github.com/?sentinel", status, "sentinel", headers, stream)
    github_router.add("/repos/owner/repo/issues/3", error)
    with pytest.raises(StageBlocked) as raised:
        github.get_issue(3)
    assert raised.value.code == code and "sentinel" not in str(raised.value)
    assert stream.closed


@pytest.mark.parametrize("error", [URLError("sentinel"), socket.timeout("sentinel"),
    IncompleteRead(b"sentinel"), BadStatusLine("sentinel"), ValueError("sentinel"),
    UnicodeDecodeError("utf8", b"\xff", 0, 1, "sentinel")])
def test_other_read_errors_are_sanitized(github, github_router, error):
    github_router.add("/repos/owner/repo/issues/3", error)
    with pytest.raises(StageBlocked) as raised:
        github.get_issue(3)
    assert raised.value.code == "SCMFailed" and "sentinel" not in str(raised.value)


@pytest.mark.parametrize("target", ["https://evil.example/", "http://api.github.com/",
    "https://sentinel@api.github.com/", "https://api.github.com:8443/", "https://api.github.com/same"])
def test_real_opener_redirect_policy(github, monkeypatch, target):
    seen = []
    global_opener = urllib.request._opener
    def response(handler, req):
        seen.append(req)
        status, body = (301 if target.endswith("/same") else 302, b"") if len(seen) == 1 else (200, b"[]")
        headers = Message()
        if len(seen) == 1:
            headers["Location"] = target
        result = addinfourl(io.BytesIO(body), headers, req.full_url, status)
        result.msg = "Moved" if status == 301 else "OK"
        return result
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", response)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", response)
    if target.endswith("/same"):
        assert github.remote_head("x") is None
        assert len(seen) == 2 and seen[1].get_header("Authorization") == "Bearer sentinel"
    else:
        with pytest.raises(StageBlocked, match="request refused") as raised:
            github.remote_head("x")
        assert raised.value.code == "SCMFailed" and len(seen) == 1
    assert urllib.request._opener is global_opener


@pytest.mark.parametrize("body", [b"{sentinel", b"\xff"])
def test_real_helper_rejects_bad_json(github, monkeypatch, body):
    def response(handler, req):
        result = addinfourl(io.BytesIO(body), {}, req.full_url, 200)
        result.msg = "OK"
        return result
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", response)
    with pytest.raises(StageBlocked, match="malformed") as raised:
        github.get_issue(3)
    assert "sentinel" not in str(raised.value)


def test_list_full_pages_keep_params(github, github_router):
    params = {"state": "open", "labels": "ready", "per_page": 100}
    for page, size in enumerate((100, 100, 7), 1):
        github_router.add("/repos/owner/repo/issues", [issue_json(page * 100 + i) for i in range(size)],
                          {**params, "page": page})
    assert len(github.eligible_issues("ready")) == 207
    assert [c[3] for c in github_router.calls] == [{**params, "page": p} for p in (1, 2, 3)]


@pytest.mark.parametrize("empty_middle", [False, True])
def test_marker_follows_short_and_empty_next_pages(github, github_router, monkeypatch, empty_middle):
    monkeypatch.setattr(github, "_api", lambda *a, **kw: pytest.fail("unexpected write"))
    params = {"state": "all", "per_page": 100}
    next_link = {"lInK": '<https://evil.example/x>; rel="prev next"'}
    batches = [[issue_json(i) for i in range(30)]] + ([[]] if empty_middle else []) + [[issue_json(90, body="marker")]]
    for page, batch in enumerate(batches, 1):
        github_router.add("/repos/owner/repo/issues", batch, {**params, "page": page},
                          next_link if page < len(batches) else {})
    assert github.find_issue("marker").number == 90
    assert len(github_router.calls) == len(batches)
    assert all(c[2] == "/repos/owner/repo/issues" for c in github_router.calls)


def test_empty_list_stops(github, github_router):
    github_router.add("/repos/owner/repo/issues", [], {"state": "all", "per_page": 100, "page": 1})
    assert github.find_issue("marker") is None and len(github_router.calls) == 1


@pytest.mark.parametrize("wrapped", [False, True])
def test_pagination_is_bounded(github, github_router, wrapped):
    for page in range(1, 101):
        github_router.add("/list", {"check_runs": [], "total_count": 0} if wrapped else [],
                          {"per_page": 100, "page": page}, {"Link": '<https://evil.example>; rel="next"'})
    with pytest.raises(StageBlocked, match="pagination exceeded 100 pages"):
        if wrapped:
            github._wrapped_pages("list", "checks", {}, "check_runs")
        else:
            github._list("list", "issues", {})
    assert len(github_router.calls) == 100


@pytest.mark.parametrize("key", ["check_runs", "workflow_runs", "jobs"])
@pytest.mark.parametrize("batches,totals,links,success", [
    ([[1, 2], [2], []], [3, 3, 3], [True, False, False], False),
    ([[1, 2], [2]], [3, 2], [True, False], False),
    ([[1, 2], [], [3]], [3, 3, 3], [True, True, False], True),
    ([[1, 2], [2, 3]], [3, 3], [True, False], True),
])
def test_wrapped_unique_completeness(github, github_router, key, batches, totals, links, success):
    for page, (ids, total, link) in enumerate(zip(batches, totals, links), 1):
        factory = {"check_runs": check, "workflow_runs": workflow, "jobs": job}[key]
        github_router.add("/wrapped", {key: [factory(i) for i in ids], "total_count": total},
                          {"per_page": 100, "page": page}, {"Link": '<x>; rel="next"'} if link else {})
    if success:
        assert [r["id"] for r in github._wrapped_pages("wrapped", key, {}, key)] == [1, 2, 3]
    else:
        with pytest.raises(StageBlocked, match=f"incomplete {key} inventory"):
            github._wrapped_pages("wrapped", key, {}, key)
    assert len(github_router.calls) == len(batches)


@pytest.mark.parametrize("payload", [None, {"title": "sentinel"}, issue_json(title={}), issue_json(labels="x")])
def test_malformed_issue(github, github_router, payload):
    github_router.add("/repos/owner/repo/issues/3", payload)
    with pytest.raises(StageBlocked, match="malformed"):
        github.get_issue(3)


@pytest.mark.parametrize("number", [None, {}, True])
def test_draft_number_is_required_nonboolean_integer(github, github_router, number):
    payload = draft_json(number=number)
    if number is None:
        del payload["number"]
    github_router.add("/repos/owner/repo/pulls", [payload],
                      {"state": "all", "head": "owner:branch", "per_page": 100, "page": 1})
    with pytest.raises(StageBlocked, match="malformed") as raised:
        github.find_draft("branch")
    assert raised.value.code == "SCMFailed" and "sentinel" not in str(raised.value)


@pytest.mark.parametrize("payload", [{}, {"ref": "x"}, [{"ref": "x", "object": {}}]])
def test_refs_require_list_and_sha(github, github_router, payload):
    github_router.add("/repos/owner/repo/git/matching-refs/heads/feat/a%23b", payload)
    with pytest.raises(StageBlocked, match="malformed"):
        github.remote_head("feat/a#b")


@pytest.mark.parametrize("payload", [issue_json(body={"x": "marker"}), issue_json(labels="x")])
def test_marker_validates_before_filter_or_write(github, github_router, monkeypatch, payload):
    monkeypatch.setattr(github, "_api", lambda *a, **kw: pytest.fail("unexpected write"))
    github_router.add("/repos/owner/repo/issues", [payload], {"state": "all", "per_page": 100, "page": 1})
    with pytest.raises(StageBlocked, match="malformed"):
        github.find_issue("marker")


@pytest.mark.parametrize("resource", ["reviews", "comments"])
@pytest.mark.parametrize("extra", [{"body": {}}, {"body": []}, {"body": 1}, {"user": []}, {"user": {"login": ["qodo[bot]"]}}])
def test_reviews_are_validated_before_identity(github, monkeypatch, resource, extra):
    record = {"id": 1, "user": ACTOR, "body": "fix", "commit_id": HEAD_SHA, **extra}
    github_records(github, monkeypatch, **{resource: [record]})
    monkeypatch.setattr("oh_factory.scm.bot_matches", lambda *a: pytest.fail("invalid actor reached matcher"))
    with pytest.raises(StageBlocked, match="malformed"):
        github.feedback(github._draft(draft_json()), BOTS)


@pytest.mark.parametrize("extra", [{"status": {}}, {"conclusion": []}, {"head_sha": None}, {"head_sha": 7}, {"id": True}])
def test_bad_checks_never_produce_green(github, monkeypatch, extra):
    github_records(github, monkeypatch, checks=[check(conclusion="success"), check(**{"id": 2, **extra})])
    with pytest.raises(StageBlocked, match="malformed"):
        github.feedback(github._draft(draft_json()), {})


def test_missing_check_head_never_produces_green(github, monkeypatch):
    failing = check(2, name="other")
    del failing["head_sha"]
    github_records(github, monkeypatch, checks=[check(conclusion="success"), failing])
    with pytest.raises(StageBlocked, match="malformed"):
        github.feedback(github._draft(draft_json()), {})
    failing["head_sha"] = HEAD_SHA
    github_records(github, monkeypatch, checks=[check(conclusion="success"), failing])
    result = github.feedback(github._draft(draft_json()), {})
    assert result.ci == "failed" and result.findings[0].source == "github-check"


@pytest.mark.parametrize("missing", [False, True])
def test_workflow_fields_are_checked_before_watchdog(github, monkeypatch, missing):
    run = workflow(status={})
    if missing:
        run = workflow()
        del run["run_number"]
    github_records(github, monkeypatch, workflows=[run])
    with pytest.raises(StageBlocked, match="malformed"):
        github.feedback(github._draft(draft_json()), {})


def test_feedback_sanitizes_consumer_failure(github, monkeypatch):
    github_records(github, monkeypatch)
    def fail(*a, **kw):
        raise AttributeError("sentinel")
    monkeypatch.setattr("oh_factory.scm.ReviewChecks._latest_by_group", fail)
    with pytest.raises(StageBlocked, match="malformed feedback response") as raised:
        github.feedback(github._draft(draft_json()), {})
    assert "sentinel" not in str(raised.value)


@pytest.mark.parametrize("payload", [{}, {"number": 1}])
def test_malformed_creation_remains_uncertain(github, monkeypatch, payload):
    monkeypatch.setattr(github, "_api", lambda *a, **kw: payload)
    with pytest.raises(StageBlocked) as raised:
        github.create_issue("title", "body")
    assert raised.value.code == "MirrorCreateUncertain"


@pytest.mark.parametrize("key", ["check_runs", "jobs"])
@pytest.mark.parametrize("payload", [{}, {"total_count": True}, {"total_count": 1, "items": [{}]},
    {"total_count": 1, "items": [{"id": True}]}, {"total_count": 1, "items": [None]}])
def test_wrapped_shapes_fail_closed(github, github_router, key, payload):
    body = {k: v for k, v in payload.items() if k != "items"}
    if "items" in payload:
        body[key] = payload["items"]
    github_router.add("/wrapped", body, {"per_page": 100, "page": 1})
    with pytest.raises(StageBlocked, match="malformed"):
        github._wrapped_pages("wrapped", key, {}, key)


@pytest.mark.parametrize("payload", [{}, [None]])
def test_annotations_shape(github, monkeypatch, payload):
    github_records(github, monkeypatch, checks=[check()])
    original = github_client.github_request
    def request(token, method, path, params=None):
        if path.endswith("/annotations"):
            return payload, {}
        return original(token, method, path, params)
    monkeypatch.setattr(github_client, "github_request", request)
    with pytest.raises(StageBlocked, match="malformed"):
        github.feedback(github._draft(draft_json()), {})


@pytest.mark.parametrize("payload", [{"workflow_runs": []}, {"total_count": 0, "workflow_runs": {}},
                                       {"total_count": True, "workflow_runs": []}])
def test_workflow_collection_shape(github, github_router, payload):
    github_router.add("/repos/owner/repo/actions/runs", payload,
                      {"head_sha": HEAD_SHA, "per_page": 100, "page": 1})
    with pytest.raises(StageBlocked, match="malformed"):
        github.feedback(github._draft(draft_json()), {})


def test_list_body_must_be_list(github, github_router):
    github_router.add("/repos/owner/repo/issues", {}, {"state": "all", "per_page": 100, "page": 1})
    with pytest.raises(StageBlocked, match="malformed"):
        github.find_issue("marker")


def test_null_review_body_normalizes_to_empty(github, monkeypatch):
    github_records(github, monkeypatch, reviews=[{"id": 1, "user": ACTOR, "commit_id": HEAD_SHA,
                                                "state": "COMMENTED", "body": None}])
    result = github.feedback(github._draft(draft_json()), BOTS)
    assert result.findings[0].body == ""


@pytest.mark.parametrize("method,path", [("POST", "/actions/runs"),
    ("GET", "/actions/runs?head_sha=reviewed&head_sha=other")])
def test_watchdog_callback_rejects_mutation_and_duplicate_query(github, monkeypatch, method, path):
    github_records(github, monkeypatch)
    def ci_passed(self, sha):
        return self.gh(method, path)
    monkeypatch.setattr("oh_factory.scm.DeliveryWatchdog.ci_passed", ci_passed)
    with pytest.raises(StageBlocked, match="malformed"):
        github.feedback(github._draft(draft_json()), {})


def test_late_failing_check_after_empty_page_is_not_lost(github, monkeypatch):
    github_records(github, monkeypatch, checks=[check(3, name="failed")])
    original = github_client.github_request
    pages = [[check(1, name="one", conclusion="success"), check(2, name="two", conclusion="success")],
             [], [check(3, name="failed")]]
    def request(token, method, path, params=None):
        if path.endswith("/check-runs"):
            page = params["page"]
            assert params["filter"] == "all" and params["per_page"] == 100
            return {"check_runs": pages[page - 1], "total_count": 3}, ({"Link": '<x>; rel="next"'} if page < 3 else {})
        return original(token, method, path, params)
    monkeypatch.setattr(github_client, "github_request", request)
    result = github.feedback(github._draft(draft_json()), {})
    assert result.ci == "failed" and result.findings[0].id == "3:1"


def test_reads_use_real_helpers_without_credential_discovery(github, monkeypatch):
    import json
    seen, paginated = [], []
    global_opener = urllib.request._opener
    def forbidden(*a, **kw):
        pytest.fail("unexpected subprocess or credential discovery")
    for name in ("_load_secret", "_load_cloud_secret"):
        monkeypatch.setattr(github_client, name, forbidden)
    monkeypatch.setattr(github_client.GitHubRepository, "__init__", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    paginate = github_client.github_paginate
    def spy(*a, **kw):
        paginated.append(a[1])
        return paginate(*a, **kw)
    monkeypatch.setattr(github_client, "github_paginate", spy)
    def response(handler, req):
        from urllib.parse import urlsplit, parse_qs
        url = urlsplit(req.full_url)
        seen.append((url.path, parse_qs(url.query)))
        assert req.get_header("Authorization") == "Bearer sentinel"
        if url.path.endswith("/issues/3"):
            data = issue_json()
        elif url.path.endswith("/issues"):
            data = [issue_json()]
        elif url.path.endswith("/pulls"):
            data = [draft_json()]
        elif url.path.endswith("/actions/runs"):
            data = {"total_count": 0, "workflow_runs": []}
        elif url.path.endswith("/check-runs"):
            data = {"total_count": 0, "check_runs": []}
        else:
            data = []
        result = addinfourl(io.BytesIO(json.dumps(data).encode()), {}, req.full_url, 200)
        result.msg = "OK"
        return result
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", response)
    assert github.get_issue(3).number == 3
    assert github.eligible_issues("ready")[0].number == 3
    assert github.find_issue("Body").number == 3
    draft = github.find_draft("factory/issue-3")
    assert draft.number == 7
    assert github.remote_head("feat/a#b") is None
    assert github.feedback(draft, BOTS).ci == "pending"
    assert paginated == ["/repos/owner/repo/issues", "/repos/owner/repo/issues", "/repos/owner/repo/pulls",
                         "/repos/owner/repo/pulls/7/reviews", "/repos/owner/repo/pulls/7/comments"]
    assert ("/repos/owner/repo/git/matching-refs/heads/feat/a%23b", {}) in seen
    assert urllib.request._opener is global_opener


def test_rate_limit_body_is_bounded_and_read_failure_uses_headers(github, github_router):
    class Unreadable(io.BytesIO):
        def read(self, size=-1):
            assert size == 4096
            raise IncompleteRead(b"sentinel")
    stream = Unreadable()
    github_router.add("/repos/owner/repo/issues/3",
        HTTPError("https://api.github.com/", 403, "sentinel", {"Retry-After": "1"}, stream))
    with pytest.raises(StageBlocked, match="rate limited") as raised:
        github.get_issue(3)
    assert raised.value.code == "SCMFailed" and stream.closed
    assert "sentinel" not in str(raised.value)


def test_raw_log_block_keeps_its_code_and_message(github, monkeypatch):
    from test_feedback_scm import job
    github_records(github, monkeypatch, workflows=[workflow()], jobs=[job()])
    def unavailable(*a, **kw):
        raise StageBlocked("check gh and connectivity", "SCMAuthRequired")
    monkeypatch.setattr(github, "_api", unavailable)
    with pytest.raises(StageBlocked, match="check gh and connectivity") as raised:
        github.feedback(github._draft(draft_json()), {})
    assert raised.value.code == "SCMAuthRequired"


@pytest.mark.parametrize("key", ["check_runs", "workflow_runs", "jobs"])
@pytest.mark.parametrize("conflicting", [False, True])
def test_wrapped_duplicate_records_must_agree(github, github_router, key, conflicting):
    first = {"check_runs": check, "workflow_runs": workflow, "jobs": job}[key](conclusion="success")
    second = {**first, "conclusion": "failure"} if conflicting else dict(first)
    for page, record in enumerate((first, second), 1):
        github_router.add("/wrapped", {key: [record], "total_count": 1},
                          {"per_page": 100, "page": page},
                          {"Link": '<https://api.github.com/wrapped>; rel="next"'} if page == 1 else {})
    if conflicting:
        with pytest.raises(StageBlocked, match=f"conflicting {key} inventory") as raised:
            github._wrapped_pages("wrapped", key, {}, key)
        assert raised.value.code == "SCMFailed"
    else:
        assert github._wrapped_pages("wrapped", key, {}, key) == [first]
    assert len(github_router.calls) == 2


def test_conflicting_duplicate_check_cannot_produce_green(github, monkeypatch):
    github_records(github, monkeypatch)
    original = github_client.github_request
    def request(token, method, path, params=None):
        if path.endswith("/check-runs"):
            first = params["page"] == 1
            return {"check_runs": [check(conclusion="success" if first else "failure")], "total_count": 1}, (
                {"Link": '<https://api.github.com/next>; rel="next"'} if first else {})
        return original(token, method, path, params)
    monkeypatch.setattr(github_client, "github_request", request)
    with pytest.raises(StageBlocked, match="conflicting check_runs inventory"):
        github.feedback(github._draft(draft_json()), {})


def test_duplicate_checks_are_validated_before_deduplication(github, github_router):
    first = check(app={"id": 1, "slug": "app"})
    second = check(app={"id": True, "slug": "app"})
    assert first == second  # Python equality alone cannot validate JSON scalar types.
    for page, record in enumerate((first, second), 1):
        github_router.add("/wrapped", {"check_runs": [record], "total_count": 1},
                          {"per_page": 100, "page": page}, {"Link": '<x>; rel="next"'} if page == 1 else {})
    with pytest.raises(StageBlocked, match="malformed"):
        github._wrapped_pages("wrapped", "check_runs", {}, "check_runs")


@pytest.mark.parametrize("relation", [
    'rel="next"', 'rel="Next"', 'rel="NEXT"', 'rel="prev NeXt"',
    'rel = "Next"', 'REL\t=\t"NeXt"', 'rel = next',
])
def test_real_response_preserves_repeated_link_headers(github, monkeypatch, relation):
    import json
    from urllib.parse import urlsplit, parse_qs
    seen = []
    def response(handler, req):
        url = urlsplit(req.full_url)
        params = parse_qs(url.query)
        seen.append((url.scheme, url.netloc, url.path, params))
        assert req.get_header("Authorization") == "Bearer sentinel"
        page = int(params["page"][0])
        headers = Message()
        if page == 1:
            headers["Link"] = '<https://api.github.com/previous>; rel="prev"'
            headers["Link"] = f'<https://evil.example/untrusted>; {relation}'
        data = [issue_json(body="unrelated" if page == 1 else "marker")]
        result = addinfourl(io.BytesIO(json.dumps(data).encode()), headers, req.full_url, 200)
        result.msg = "OK"
        return result
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", response)
    monkeypatch.setattr(github, "_api", lambda *a, **kw: pytest.fail("unexpected write"))
    assert github.find_issue("marker").number == 3
    assert seen == [("https", "api.github.com", "/repos/owner/repo/issues",
                     {"state": ["all"], "per_page": ["100"], "page": [str(page)]}) for page in (1, 2)]


@pytest.mark.parametrize("resource", ["check_runs", "workflow_runs"])
@pytest.mark.parametrize("sha", [
    "", " \t\r\n", HEAD_SHA + " ", " " + HEAD_SHA, HEAD_SHA + "\n", HEAD_SHA.upper(),
    "not-a-commit-sha", "g" * 40, "a" * 39, "a" * 41,
])
def test_malformed_head_sha_cannot_hide_failing_ci(github, monkeypatch, resource, sha):
    checks = [check(conclusion="success")]
    workflows = [workflow(conclusion="success")]
    if resource == "check_runs":
        checks.append(check(2, name="failing", head_sha=sha))
    else:
        workflows.append(workflow(2, head_sha=sha))
    github_records(github, monkeypatch, checks=checks, workflows=workflows)
    with pytest.raises(StageBlocked, match=f"malformed {resource} response") as raised:
        github.feedback(github._draft(draft_json()), {})
    assert raised.value.code == "SCMFailed"


@pytest.mark.parametrize("sha", [HEAD_SHA + " ", " " + HEAD_SHA, HEAD_SHA + "\n", HEAD_SHA.upper(),
                                  "not-a-commit-sha", "g" * 40, "a" * 39, "a" * 41])
def test_job_head_sha_is_validated_before_filtering(github, github_router, sha):
    from test_feedback_scm import job
    github_router.add("/wrapped", {"jobs": [job(head_sha=sha)], "total_count": 1},
                      {"per_page": 100, "page": 1})
    with pytest.raises(StageBlocked, match="malformed jobs response"):
        github._wrapped_pages("wrapped", "jobs", {}, "jobs")


@pytest.mark.parametrize("extra", [{}, {"name": None}, {"name": ""}, {"name": " \t"}, {"name": {}}, {"name": 1}])
def test_malformed_check_name_cannot_alias_unnamed_check(github, monkeypatch, extra):
    failed = check()
    failed.pop("name")
    failed.update(extra)
    github_records(github, monkeypatch, checks=[failed, check(2, name="unnamed check", conclusion="success")])
    with pytest.raises(StageBlocked, match="malformed check_runs"):
        github.feedback(github._draft(draft_json()), {})


@pytest.mark.parametrize("app", [None, {}, {"id": 1}, {"slug": "app"},
    {"id": 1, "slug": None}, {"id": 1, "slug": ""}, {"id": 1, "slug": " \t"},
    {"id": 1, "slug": " app "}, {"id": 0, "slug": "app"}, {"id": -1, "slug": "app"},
    {"id": True, "slug": "app"}, {"id": 1, "slug": []}])
def test_malformed_check_app_cannot_enter_grouping(github, monkeypatch, app):
    github_records(github, monkeypatch, checks=[check(app=app), check(2, conclusion="success")])
    with pytest.raises(StageBlocked, match="malformed check_runs"):
        github.feedback(github._draft(draft_json()), {})


@pytest.mark.parametrize("extra", [{"id": 0}, {"id": -1}, {"workflow_id": 0}, {"workflow_id": -1},
    {"run_number": 0}, {"run_number": -1}, {"event": None}, {"event": ""}, {"event": " \t"},
    {"head_branch": ""}, {"head_branch": " \t"}, {"run_attempt": 0}, {"check_suite_id": 0}])
def test_malformed_workflow_grouping_identity_is_rejected(github, monkeypatch, extra):
    github_records(github, monkeypatch, workflows=[workflow(**extra), workflow(2, conclusion="success")])
    with pytest.raises(StageBlocked, match="malformed workflow_runs"):
        github.feedback(github._draft(draft_json()), {})


@pytest.mark.parametrize("extra", [{"id": 0}, {"id": -1}, {"check_suite": {"id": 0}}])
def test_malformed_check_order_and_suite_identity_is_rejected(github, monkeypatch, extra):
    github_records(github, monkeypatch, checks=[check(**extra), check(2, conclusion="success")])
    with pytest.raises(StageBlocked, match="malformed check_runs"):
        github.feedback(github._draft(draft_json()), {})


def test_branchless_workflow_still_has_valid_grouping_identity(github, monkeypatch):
    github_records(github, monkeypatch, workflows=[workflow(head_branch=None, conclusion="success")])
    assert github.feedback(github._draft(draft_json()), {}).ci == "passed"


@pytest.mark.parametrize("app,expected", [
    ({"id": 22, "slug": "same-app"}, "failed"),
    ({"id": 11, "slug": "renamed-app"}, "passed"),
])
def test_check_grouping_uses_stable_app_id(github, monkeypatch, app, expected):
    github_records(github, monkeypatch, checks=[check(app={"id": 11, "slug": "same-app"}),
                   check(2, app=app, conclusion="success")])
    result = github.feedback(github._draft(draft_json()), {})
    assert result.ci == expected
    assert [finding.actor_id for finding in result.findings] == ([11] if expected == "failed" else [])


@pytest.mark.parametrize("across_pages", [False, True])
def test_conflicting_duplicate_workflow_cannot_produce_green(github, monkeypatch, across_pages):
    github_records(github, monkeypatch)
    original = github_client.github_request
    def request(token, method, path, params=None):
        if path.endswith("/actions/runs"):
            records = [workflow(), workflow(conclusion="success")]
            if across_pages:
                records = records[params["page"] - 1:params["page"]]
            return {"workflow_runs": records, "total_count": 1}, (
                {"Link": '<https://evil.example>; rel="next"'} if across_pages and params["page"] == 1 else {})
        return original(token, method, path, params)
    monkeypatch.setattr(github_client, "github_request", request)
    with pytest.raises(StageBlocked, match="conflicting workflow_runs inventory"):
        github.feedback(github._draft(draft_json()), {})


@pytest.mark.parametrize("total", [1, 2])
def test_short_workflow_page_with_next_cannot_hide_failure(github, monkeypatch, total):
    github_records(github, monkeypatch)
    original = github_client.github_request
    pages = []
    def request(token, method, path, params=None):
        if path.endswith("/actions/runs"):
            assert path == "/repos/owner/repo/actions/runs"
            page = params["page"]
            pages.append(page)
            run = workflow(conclusion="success") if page == 1 else workflow(2, conclusion="cancelled")
            return {"workflow_runs": [run], "total_count": total}, (
                {"Link": '<https://evil.example>; rel="next"'} if page == 1 else {})
        return original(token, method, path, params)
    monkeypatch.setattr(github_client, "github_request", request)
    if total == 1:
        with pytest.raises(StageBlocked, match="incomplete workflow_runs inventory"):
            github.feedback(github._draft(draft_json()), {})
    else:
        assert github.feedback(github._draft(draft_json()), {}).ci == "failed"
    assert pages == [1, 2]


@pytest.mark.parametrize("count", [100, 101])
def test_validated_workflows_reach_watchdog_across_pages(github, monkeypatch, count):
    github_records(github, monkeypatch)
    original = github_client.github_request
    runs = [workflow(i, workflow_id=i, conclusion="success") for i in range(1, count + 1)]
    pages = []
    def request(token, method, path, params=None):
        if path.endswith("/actions/runs"):
            page = params["page"]
            pages.append(page)
            return {"workflow_runs": runs[(page - 1) * 100:page * 100], "total_count": count}, {}
        return original(token, method, path, params)
    monkeypatch.setattr(github_client, "github_request", request)
    assert github.feedback(github._draft(draft_json()), {}).ci == "passed"
    assert pages == [1, 2]
