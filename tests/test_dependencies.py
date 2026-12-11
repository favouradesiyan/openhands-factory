"""Upstream GitHub completion semantics without provider calls or writes."""

from dataclasses import replace

import pytest

from oh_factory.dependencies import dependency_numbers
from oh_factory.errors import StageBlocked
from oh_factory.scm import GitHub
from test_delivery import delivery, enable, submit
from test_feedback import finding, publish
from test_scm import github, issue_json


@pytest.mark.parametrize("text", ["", "#0", "#-1", "#1oops", "42", "#1,", "#1, unknown"])
def test_declared_malformed_dependencies_fail_closed(text):
    with pytest.raises(StageBlocked, match="malformed Depends on"):
        dependency_numbers("Depends on: " + text)


def test_parser_keeps_upstream_numbers_and_ignores_ordinary_prose():
    assert dependency_numbers("Text #99\ndepends ON: #42 and #43\nDepends on: #42, #44") == [42, 43, 44]
    with pytest.raises(StageBlocked, match="malformed Depends on"):
        dependency_numbers("Depends on:\n#42")


@pytest.mark.parametrize("state,reason,complete", [
    ("open", None, False), ("open", "completed", False),
    ("closed", "not_planned", False), ("closed", None, False),
    ("closed", "unknown", False), ("closed", "completed", True),
])
def test_github_requires_closed_as_completed(github, monkeypatch, state, reason, complete):
    requests = []

    def get(path):
        requests.append(path)
        return issue_json(42, state=state, state_reason=reason)

    monkeypatch.setattr(github, "_api", get)
    assert github.completed_dependency(42) is complete
    assert github.completed_dependency(42) is complete
    assert requests == ["repos/owner/repo/issues/42"] * 2  # Recheck; no stale completion cache.


@pytest.mark.parametrize("payload", [
    None, [], {}, issue_json(42, pull_request={}), issue_json(43),
    issue_json(True), issue_json(42, state="unknown"),
    issue_json(42, html_url="https://attacker.invalid/owner/repo/issues/42"),
    issue_json(42, html_url="https://github.com/other/repo/issues/42"),
])
def test_github_dependency_identity_and_type_are_verified(github, monkeypatch, payload):
    monkeypatch.setattr(github, "_api", lambda path: payload)
    with pytest.raises(StageBlocked) as failure:
        github.completed_dependency(42)
    assert failure.value.code == "DependencyUnavailable"
    assert "#42" in str(failure.value)


@pytest.mark.parametrize("error", [
    StageBlocked("404 sentinel", "SCMFailed"), StageBlocked("token sentinel", "SCMAuthRequired"),
    StageBlocked("timeout sentinel", "SCMFailed"), ValueError("malformed JSON sentinel"),
])
def test_unavailable_dependency_reports_sanitized_action(github, monkeypatch, error):
    def get(path):
        raise error

    monkeypatch.setattr(github, "_api", get)
    with pytest.raises(StageBlocked) as failure:
        github.completed_dependency(42)
    assert failure.value.code == "DependencyUnavailable"
    assert "#42" in str(failure.value) and "retry" in str(failure.value)
    assert "sentinel" not in str(failure.value)


def with_dependency(delivery, monkeypatch, state="closed", reason="completed"):
    scm = delivery[2]
    scm.issues[3] = replace(scm.issues[3], body=scm.issues[3].body + "\nDepends on: #42")
    dependency = issue_json(42, state=state, state_reason=reason)
    wire = GitHub("owner/repo", "TOKEN", env={"TOKEN": "fixture"})
    monkeypatch.setattr(wire, "_api", lambda path: dependency)
    monkeypatch.setattr(scm, "completed_dependency", wire.completed_dependency, raising=False)
    return dependency


def test_completed_dependency_without_factory_pr_admits(delivery, monkeypatch):
    with_dependency(delivery, monkeypatch)
    assert delivery[2].draft is None
    assert submit(delivery)["status"] == "dry-run"
    assert delivery[3].calls == ["planner", "plan_reviewer", "implementer", "diff_reviewer"]


@pytest.mark.parametrize("state,reason", [("open", None), ("closed", "not_planned"), ("closed", None)])
def test_incomplete_dependency_prevents_checkout_and_execution(delivery, monkeypatch, state, reason):
    with_dependency(delivery, monkeypatch, state, reason)
    monkeypatch.setattr(delivery[2], "checkout", lambda *a: pytest.fail("checkout must not start"))
    with pytest.raises(StageBlocked, match="#42 must be closed as completed") as failure:
        submit(delivery)
    assert failure.value.code == "DependencyPending"
    assert not delivery[3].calls
    assert delivery[1].delivery("demo:issue-3") is None


@pytest.mark.parametrize("stage", ["planner", "diff_reviewer"])
def test_reopened_dependency_stops_next_stage_or_publication_and_poll_recovers(delivery, monkeypatch, stage):
    dependency = with_dependency(delivery, monkeypatch)
    enable(delivery)
    delivery[3].hooks[stage] = lambda workspace: dependency.update(state="open", state_reason="reopened")
    result = submit(delivery)
    assert result["status"] == "blocked" and result["error_code"] == "DependencyPending"
    assert delivery[2].pushes == delivery[2].creates == 0
    assert delivery[3].calls == (["planner"] if stage == "planner" else
                                  ["planner", "plan_reviewer", "implementer", "diff_reviewer"])
    delivery[3].hooks.clear()
    dependency.update(state="closed", state_reason="completed")
    assert delivery[-1].tick("demo")["status"] == "published"


def test_unavailable_dependency_does_not_start_work(delivery, monkeypatch):
    with_dependency(delivery, monkeypatch)

    def unavailable(number):
        raise StageBlocked("cannot verify GitHub prerequisite #42; retry", "DependencyUnavailable")

    monkeypatch.setattr(delivery[2], "completed_dependency", unavailable)
    monkeypatch.setattr(delivery[2], "checkout", lambda *a: pytest.fail("checkout must not start"))
    with pytest.raises(StageBlocked) as failure:
        submit(delivery)
    assert failure.value.code == "DependencyUnavailable" and not delivery[3].calls


def test_reopened_dependency_stops_feedback_verifier_before_dispatch(delivery, monkeypatch):
    dependency = with_dependency(delivery, monkeypatch)
    old = publish(delivery)
    scm, agents = delivery[2:4]
    scm.findings = [finding(delivery)]
    original = scm.feedback

    def reopen(draft, bots):
        dependency.update(state="open", state_reason="reopened")
        return original(draft, bots)

    monkeypatch.setattr(scm, "feedback", reopen)
    result = submit(delivery)
    assert result["error_code"] == "DependencyPending" and result["status"] == "blocked"
    assert len(agents.calls) == 4 and scm.pushes == 1 and scm.updates == 0
    assert result["reviewed_sha"] == old["reviewed_sha"] and not result.get("repairs")
    child = f"{result['job_id']}:feedback:{scm.findings[0].key}"
    assert delivery[1].stages(child)[0].attempts == 0
    monkeypatch.setattr(scm, "feedback", original)
    dependency.update(state="closed", state_reason="completed")
    agents.replies["diff_reviewer"] = "VERDICT: REJECT"
    assert delivery[-1].tick("demo")["status"] == "published"
    assert len(agents.calls) == 5 and scm.pushes == 1
