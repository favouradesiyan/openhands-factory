"""Draft mutations through the real pinned helper, without network access."""
import io
import json
import urllib.request
from email.message import Message
from http.client import IncompleteRead
from urllib.error import URLError
from urllib.response import addinfourl

import pytest

from oh_factory.errors import StageBlocked
from test_scm import draft_json, github
from test_delivery import FakeSCM


def respond(req, status, body, headers=None):
    response = addinfourl(io.BytesIO(body), headers or Message(), req.full_url, status)
    response.msg = "fixture"
    return response


@pytest.mark.parametrize("existing", [False, True])
def test_publish_uses_pinned_transport_and_scoped_token(github, monkeypatch, existing):
    draft = github._draft(draft_json()) if existing else None
    monkeypatch.setattr(github, "find_draft", lambda branch: draft)
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: pytest.fail("PR write invoked gh"))
    requests = []

    def request(handler, req):
        requests.append(req)
        assert req.full_url == "https://api.github.com/repos/owner/repo/pulls" + ("/7" if existing else "")
        assert req.get_method() == ("PATCH" if existing else "POST")
        assert req.get_header("Authorization") == "Bearer sentinel"
        assert req.get_header("X-github-api-version") == "2022-11-28"
        payload = json.loads(req.data)
        assert payload == ({"body": draft_json()["body"]} if existing else {
            "title": FakeSCM().issues[3].title, "body": draft_json()["body"],
            "head": "factory/issue-3", "base": "main", "draft": True})
        return respond(req, 200 if existing else 201, json.dumps(draft_json()).encode())

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    result = github.publish(FakeSCM().issues[3], "main", "factory/issue-3", "reviewed", draft_json()["body"])
    assert result.number == 7 and result.sha == "reviewed" and result.draft
    assert len(requests) == 1


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("target", ["https://api.github.com/redirected", "https://evil.example/",
                                   "http://api.github.com/redirected"])
def test_writes_never_follow_redirects(github, monkeypatch, method, status, target):
    requests = []

    def request(handler, req):
        requests.append(req)
        headers = Message()
        headers["Location"] = target
        return respond(req, status, b"", headers)

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", request)
    with pytest.raises(StageBlocked, match="redirect refused") as raised:
        github._api("repos/owner/repo/pulls", method, {"body": "private"})
    assert raised.value.code == "SCMFailed" and len(requests) == 1


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("status,headers,body,code", [
    (401, {}, b"sentinel", "SCMAuthRequired"), (403, {}, b"sentinel", "SCMAuthRequired"),
    (403, {"X-RateLimit-Remaining": "0"}, b"sentinel", "SCMFailed"),
    (403, {"Retry-After": "2"}, b"sentinel", "SCMFailed"),
    (403, {}, b"secondary rate limit sentinel", "SCMFailed"),
    (429, {}, b"sentinel", "SCMFailed"), (422, {}, b"sentinel", "SCMFailed"),
    (503, {}, b"sentinel", "SCMFailed"),
])
def test_write_errors_are_sanitized_without_retry(github, monkeypatch, method, status, headers, body, code):
    responses = []

    def request(handler, req):
        response = respond(req, status, body, headers)
        responses.append(response)
        return response

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    with pytest.raises(StageBlocked) as raised:
        github._api("repos/owner/repo/pulls", method, {})
    assert raised.value.code == code
    assert method in str(raised.value) and "sentinel" not in str(raised.value)
    assert len(responses) == 1 and responses[0].closed


@pytest.mark.parametrize("failure", [URLError("sentinel"), TimeoutError("sentinel"),
                                     IncompleteRead(b"sentinel"), b"{sentinel", b"\xff"])
def test_ambiguous_create_is_reconciled_before_next_write(github, monkeypatch, failure):
    requests = []
    created = False

    def request(handler, req):
        nonlocal created
        requests.append(req.get_method())
        if req.get_method() == "GET":
            payload = [draft_json()] if created else []
        elif req.get_method() == "POST":
            created = True  # Server committed the write before the response was lost.
            if isinstance(failure, Exception):
                raise failure
            return respond(req, 201, failure)
        else:
            assert req.get_method() == "PATCH"
            payload = draft_json()
        return respond(req, 200, json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    args = (FakeSCM().issues[3], "main", "factory/issue-3", "reviewed", draft_json()["body"])
    with pytest.raises(StageBlocked) as raised:
        github.publish(*args)
    assert raised.value.code == "SCMFailed" and "sentinel" not in str(raised.value)
    assert requests == ["GET", "POST"]
    assert github.publish(*args).number == 7
    assert requests == ["GET", "POST", "GET", "PATCH"]


@pytest.mark.parametrize("payload,code", [
    ({"head": {"repo": {"full_name": "owner/repo"}, "ref": "factory/issue-3", "sha": "other"}}, "HeadMismatch"),
    ({"draft": False}, "DraftMismatch"), ({"body": "wrong marker"}, "DraftMismatch"),
    ({"number": True}, "SCMFailed"),
])
def test_real_write_responses_still_require_delivery_identity(github, monkeypatch, payload, code):
    monkeypatch.setattr(github, "find_draft", lambda branch: None)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", lambda handler, req:
        respond(req, 201, json.dumps(draft_json(**payload)).encode()))
    with pytest.raises(StageBlocked) as raised:
        github.publish(FakeSCM().issues[3], "main", "factory/issue-3", "reviewed", draft_json()["body"])
    assert raised.value.code == code
