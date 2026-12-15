"""Issue create status and uncertainty through the real pinned HTTP helper."""
import json
import urllib.request
from email.message import Message
from http.client import IncompleteRead
from urllib.error import URLError

import pytest

from oh_factory.errors import StageBlocked
from test_github_writes import respond
from test_scm import github, issue_json


def test_issue_creation_uses_scoped_token_and_no_labels(github, monkeypatch):
    requests = []
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: pytest.fail("issue create invoked gh"))

    def request(handler, req):
        requests.append(req)
        assert req.full_url == "https://api.github.com/repos/owner/repo/issues"
        assert req.get_method() == "POST"
        assert req.get_header("Authorization") == "Bearer sentinel"
        assert req.get_header("X-github-api-version") == "2022-11-28"
        assert json.loads(req.data) == {"title": "Child", "body": "Acceptance checks"}
        return respond(req, 201, json.dumps(issue_json(
            title="Child", body="Acceptance checks", labels=[])).encode())

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    issue = github.create_issue("Child", "Acceptance checks")
    assert issue.number == 3 and issue.labels == () and len(requests) == 1


@pytest.mark.parametrize("status", [200, 202, 204, 401, 403, 422, 429, 500, 503])
def test_only_authoritative_422_is_rejected_without_reading_body(github, monkeypatch, status):
    responses = []

    def request(handler, req):
        response = respond(req, status, b"sentinel")
        monkeypatch.setattr(response, "read", lambda *a: pytest.fail("unexpected response body read"))
        responses.append(response)
        return response

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    with pytest.raises(StageBlocked) as error:
        github.create_issue("Child", "Acceptance checks")
    assert error.value.code == ("MirrorCreateRejected" if status == 422 else "MirrorCreateUncertain")
    assert "sentinel" not in str(error.value)
    assert len(responses) == 1 and responses[0].closed


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("target", ["https://api.github.com/redirected", "https://evil.example/",
                                   "http://api.github.com/redirected"])
def test_issue_redirects_never_replay_the_write(github, monkeypatch, status, target):
    requests = []

    def request(handler, req):
        requests.append(req)
        headers = Message()
        headers["Location"] = target
        return respond(req, status, b"sentinel", headers)

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", request)
    with pytest.raises(StageBlocked) as error:
        github.create_issue("Child", "Acceptance checks")
    assert error.value.code == "MirrorCreateUncertain" and len(requests) == 1


@pytest.mark.parametrize("failure", [URLError("sentinel HTTP 422"), TimeoutError("sentinel"),
                                     IncompleteRead(b"sentinel"), b"{sentinel", b"\xff"])
def test_issue_transport_or_decode_failure_never_retries(github, monkeypatch, failure):
    requests = []

    def request(handler, req):
        requests.append(req)
        if isinstance(failure, Exception):
            raise failure
        return respond(req, 201, failure)

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", request)
    with pytest.raises(StageBlocked) as error:
        github.create_issue("Child", "Acceptance checks")
    assert error.value.code == "MirrorCreateUncertain" and len(requests) == 1
    assert "sentinel" not in str(error.value)


@pytest.mark.parametrize("changes", [
    {"number": True}, {"number": 0}, {"html_url": "https://github.com/other/repo/issues/3"},
    {"html_url": "https://github.com/owner/repo/issues/3?unexpected"},
    {"pull_request": {}}, {"state": "closed"}, {"labels": [{"name": "factory:ready"}]},
    {"title": "changed"}, {"body": "changed"},
])
def test_created_issue_must_still_match_frozen_request(github, monkeypatch, changes):
    payload = issue_json(title="Child", body="Acceptance checks", labels=[])
    payload.update(changes)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", lambda handler, req:
        respond(req, 201, json.dumps(payload).encode()))
    with pytest.raises(StageBlocked) as error:
        github.create_issue("Child", "Acceptance checks")
    assert error.value.code == "MirrorCreateUncertain"
