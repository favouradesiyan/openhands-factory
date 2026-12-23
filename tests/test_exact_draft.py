"""Republication stays bound to the recorded draft, on the wire and across Delivery settlement."""
from dataclasses import replace
from urllib.error import URLError

import pytest

from oh_factory._vendor import github_client
from oh_factory.errors import StageBlocked, StateReconciliationError
from oh_factory.gitlab import GitLab
from oh_factory.scm import GitHub
from test_delivery import FakeSCM, delivery, submit  # noqa: F401
from test_feedback import finding, publish, repair, restart
from test_gitlab import API, PROJECT
from test_gitlab_project_token import TOKEN
from test_watchdog_status import handoff  # noqa: F401

ISSUE = FakeSCM().issues[3]
BRANCH = "factory/issue-3"
BODY = f"<!-- oh-factory issue: {ISSUE.url} -->\nupdated"
OLD_BODY = f"<!-- oh-factory issue: {ISSUE.url} -->\nold"
ABSENT = object()
MALFORMED_SHAS = [False, 0, [], {}, True, 7, ["reviewed"]]
BLANK_URLS = ["", " ", "\t\n"]


class Wire:
    """Serve one draft through a real adapter; tests override single provider responses."""

    def __init__(self, provider, monkeypatch):
        self.provider, self.calls, self.lost = provider, [], None
        self.body, self.sha = OLD_BODY, "reviewed"
        self.listed, self.detail, self.reply = None, {}, {}
        self.reads = []  # Overrides for the next numbered reads; later reads use detail.
        self.token = dict(TOKEN)
        if provider == "github":
            self.scm = GitHub("owner/repo", "TOKEN", env={"TOKEN": "fixture"})
            monkeypatch.setattr(github_client, "github_request", lambda token, method, path, body=None, **kw:
                                (self.request(method, path, body), {}))
            monkeypatch.setattr(github_client, "github_paginate", lambda token, path, params:
                                self.request("GET", path))
        else:
            self.scm = GitLab("owner/repo", "TOKEN", API, env={"TOKEN": "fixture"})
            self.scm._project_data = PROJECT
            monkeypatch.setattr(self.scm.transport, "request", lambda method, path, params=None, body=None:
                                self.request(method, path, body))
            monkeypatch.setattr(self.scm.transport, "pages", lambda path, params=None: self.request("GET", path))

    def draft(self, number=7, *, ready=False, closed=False, sha=..., body=..., foreign=False,
              base="main", **raw):
        sha, body = self.sha if sha is ... else sha, self.body if body is ... else body
        if self.provider == "github":
            data = {"number": number, "html_url": f"https://github.com/owner/repo/pull/{number}",
                    "base": {"repo": {"full_name": "owner/repo"}, "ref": base},
                    "head": {"repo": {"full_name": "other/repo" if foreign else "owner/repo"},
                             "ref": BRANCH, "sha": sha},
                    "body": body, "draft": not ready, "state": "closed" if closed else "open"}
        else:
            data = {"iid": number, "web_url": f"https://gitlab.example/owner/repo/-/merge_requests/{number}",
                    "source_project_id": 99 if foreign else 42, "target_project_id": 42, "target_branch": base,
                    "source_branch": BRANCH, "sha": sha, "description": body, "draft": not ready,
                    "state": "closed" if closed else "opened"}
        return {key: value for key, value in {**data, **raw}.items() if value is not ABSENT}

    def request(self, method, path, body=None):
        self.calls.append((method, path))
        if path.endswith("/personal_access_tokens/self"):
            return self.token
        if "/access_tokens/" in path:
            return {**self.token, "access_level": 40}
        if method == "GET" and path == self.collection:
            return [self.draft()] if self.listed is None else self.listed
        if method == "GET":
            assert path == self.numbered, "followed an unverified number"
            return self.draft(**(self.reads.pop(0) if self.reads else self.detail))
        self.body = body["body" if self.provider == "github" else "description"]
        if self.lost:
            error, self.lost = self.lost, None
            raise error  # The provider committed the update before its reply was lost.
        return self.draft(**self.reply)

    @property
    def collection(self):
        return "/repos/owner/repo/pulls" if self.provider == "github" else "/projects/42/merge_requests"

    @property
    def numbered(self):
        return self.collection + "/7"

    @property
    def link(self):
        return "html_url" if self.provider == "github" else "web_url"

    @property
    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    @property
    def update(self):
        return ("PATCH" if self.provider == "github" else "PUT"), self.numbered

    def publish(self, expected=7):
        return self.scm.publish(ISSUE, "main", BRANCH, "reviewed", BODY, expected_number=expected)


@pytest.fixture(params=["github", "gitlab"])
def wire(request, monkeypatch):
    return Wire(request.param, monkeypatch)


@pytest.fixture
def gitlab_wire(monkeypatch):
    return Wire("gitlab", monkeypatch)


def refused(wire, code="DraftMismatch", **kwargs):
    with pytest.raises(StageBlocked) as error:
        wire.publish(**kwargs)
    assert error.value.code == code, error.value


def test_update_authorizes_then_reads_the_numbered_draft_last(wire):
    draft = wire.publish()
    assert (draft.number, draft.body) == (7, BODY)
    authorization = [] if wire.provider == "github" else [
        ("GET", "/personal_access_tokens/self"), ("GET", f"/projects/42/access_tokens/{TOKEN['id']}")]
    assert wire.calls == [*authorization, ("GET", wire.collection), ("GET", wire.numbered), wire.update]


@pytest.mark.parametrize("number", [True, 0, -7, "7", 7.0])
def test_invalid_expected_number_never_reaches_the_provider(wire, number):
    refused(wire, expected=number)
    assert wire.calls == []


@pytest.mark.parametrize("numbers", [[], [8], [7, 7], [7, 8]])
def test_missing_replaced_or_ambiguous_draft_is_never_written(wire, numbers):
    wire.listed = [wire.draft(number) for number in numbers]
    refused(wire)
    assert wire.writes == [] and ("GET", wire.numbered) not in wire.calls


@pytest.mark.parametrize("number", [True, "7", 0, None, "7/../8"])
def test_malformed_listed_number_never_selects_a_resource(wire, number):
    wire.listed = [wire.draft(number)]
    refused(wire, "SCMFailed")
    assert wire.calls[-1] == ("GET", wire.collection)


@pytest.mark.parametrize("detail,code", [
    ({"ready": True}, "DraftMismatch"), ({"closed": True}, "DraftMismatch"),
    ({"sha": "moved"}, "HeadMismatch"), ({"base": "other"}, "DraftMismatch"),
    ({"body": "foreign"}, "DraftMismatch"), ({"number": 8}, "DraftMismatch"),
    ({"number": True}, "SCMFailed"), ({"draft": "false"}, "SCMFailed"), ({"draft": None}, "SCMFailed"),
    ({"state": None}, "SCMFailed"), ({"foreign": True}, None),
])
def test_change_visible_at_the_final_numbered_read_prevents_the_write(wire, detail, code):
    wire.detail = detail
    if code is None:
        code = "DraftMismatch" if wire.provider == "github" else "SourceMismatch"
    refused(wire, code)
    assert wire.calls[-1] == ("GET", wire.numbered) and wire.writes == []


@pytest.mark.parametrize("reply,code", [
    ({"number": 8}, "DraftMismatch"), ({"number": True}, "SCMFailed"), ({"body": OLD_BODY}, "DraftMismatch"),
    ({"ready": True}, "DraftMismatch"), ({"sha": "moved"}, "HeadMismatch"),
])
def test_write_reply_must_confirm_the_same_draft_and_body(wire, reply, code):
    wire.reply = reply
    refused(wire, code)
    assert wire.writes == [wire.update]


def test_null_body_reply_does_not_confirm_the_requested_body(wire):
    wire.reply = {"body": None}
    refused(wire)
    assert wire.writes == [wire.update]


def test_unprepared_write_reply_cannot_redirect_the_reread(gitlab_wire, monkeypatch):
    monkeypatch.setattr("oh_factory.gitlab.time.sleep", lambda seconds: None)
    gitlab_wire.reply = {"number": 8, "sha": None}
    refused(gitlab_wire)
    assert gitlab_wire.calls[-1] == gitlab_wire.update


@pytest.fixture
def waits(monkeypatch):
    waits = []
    monkeypatch.setattr("oh_factory.gitlab.time.sleep", waits.append)
    return waits


@pytest.mark.parametrize("expected", [7, None])
@pytest.mark.parametrize("pending", [0, 1])
@pytest.mark.parametrize("sha", MALFORMED_SHAS)
def test_malformed_head_read_is_not_polled_into_a_write(gitlab_wire, waits, sha, pending, expected):
    # Every later read is valid, so only the malformed response itself can stop the write.
    gitlab_wire.reads = [{"sha": None}] * pending + [{"sha": sha}]
    refused(gitlab_wire, "SCMFailed", expected=expected)
    assert gitlab_wire.calls.count(("GET", gitlab_wire.numbered)) == pending + 1
    assert gitlab_wire.writes == [] and len(waits) == pending


@pytest.mark.parametrize("change,code", [
    ({"foreign": True}, "SourceMismatch"), ({"number": 8}, "DraftMismatch"),
    ({"state": None}, "SCMFailed"), ({"draft": None}, "SCMFailed"), ({"web_url": ""}, "SCMFailed"),
])
@pytest.mark.parametrize("pending", [0, 1])
def test_each_pending_read_is_validated_before_the_next(gitlab_wire, waits, pending, change, code):
    gitlab_wire.reads = [{"sha": None}] * pending + [{"sha": None, **change}]
    refused(gitlab_wire, code)
    assert gitlab_wire.calls.count(("GET", gitlab_wire.numbered)) == pending + 1
    assert gitlab_wire.writes == [] and len(waits) == pending


@pytest.mark.parametrize("sha", [None, "", ABSENT])
def test_pending_head_is_still_polled_within_bounds(gitlab_wire, waits, sha):
    gitlab_wire.reads = [{"sha": sha}] * 3
    assert gitlab_wire.publish().body == BODY
    assert gitlab_wire.writes == [gitlab_wire.update] and len(waits) == 3
    gitlab_wire.detail, gitlab_wire.calls = {"sha": sha}, []
    refused(gitlab_wire, "MRNotReady")
    assert gitlab_wire.calls.count(("GET", gitlab_wire.numbered)) == 4 and gitlab_wire.writes == []


@pytest.mark.parametrize("sha", [None, "", ABSENT])
def test_pending_creation_reply_is_still_polled(gitlab_wire, waits, sha):
    gitlab_wire.listed, gitlab_wire.reply = [], {"sha": sha}
    assert gitlab_wire.publish(expected=None).sha == "reviewed"
    assert gitlab_wire.calls[-2:] == [("POST", gitlab_wire.collection), ("GET", gitlab_wire.numbered)]


@pytest.mark.parametrize("sha", MALFORMED_SHAS)
def test_malformed_creation_reply_is_not_followed(gitlab_wire, waits, sha):
    gitlab_wire.listed, gitlab_wire.reply = [], {"sha": sha}
    refused(gitlab_wire, "SCMFailed", expected=None)
    assert gitlab_wire.calls[-1] == ("POST", gitlab_wire.collection) and waits == []


@pytest.mark.parametrize("expected", [7, None])
@pytest.mark.parametrize("reply,code", [
    ({"sha": None, "ready": True, "body": OLD_BODY}, "SCMFailed"),
    ({"sha": "", "ready": True, "body": OLD_BODY}, "DraftMismatch"),
    ({"sha": None}, "SCMFailed"), ({"sha": ABSENT}, "SCMFailed"), ({"sha": ""}, "HeadMismatch"),
    *(({"sha": sha}, "SCMFailed") for sha in MALFORMED_SHAS),
])
def test_later_valid_read_cannot_mask_a_contradictory_update_reply(gitlab_wire, waits, reply, code, expected):
    gitlab_wire.reply = reply
    refused(gitlab_wire, code, expected=expected)
    assert gitlab_wire.calls[-1] == gitlab_wire.update and waits == []


@pytest.mark.parametrize("url", BLANK_URLS)
def test_blank_draft_url_is_refused_at_every_boundary(wire, url):
    wire.reads = [{wire.link: url}]
    refused(wire, "SCMFailed")
    assert wire.calls[-1] == ("GET", wire.numbered) and wire.writes == []
    wire.reply = {wire.link: url}
    refused(wire, "SCMFailed")
    assert wire.writes == [wire.update]
    wire.listed = []
    refused(wire, "SCMFailed", expected=None)
    assert wire.writes == [wire.update, ("POST", wire.collection)]


@pytest.mark.parametrize("url", BLANK_URLS)
def test_blank_update_url_keeps_the_saved_link_and_intent_until_retry(delivery, wire, url):
    cfg, store, scm, agents, _ = delivery
    if wire.provider == "gitlab":
        cfg.projects["demo"].scm = "gitlab"
        scm.canonical_repo = API + "/projects/42"
        scm.repo_aliases = {"owner/repo", scm.canonical_repo}
    old = publish(delivery)
    scm.findings = [finding(delivery)]
    repair(delivery)
    wire.reply = {wire.link: url}

    def real_publish(issue, base, branch, sha, body, **kwargs):
        wire.sha = sha
        return wire.scm.publish(issue, base, branch, sha, body, **kwargs)

    scm.publish = real_publish
    result = submit(delivery)
    assert result["error_code"] == "SCMFailed", result
    saved = store.delivery(old["job_id"])
    assert old["draft_url"] and (saved["draft_number"], saved["draft_url"]) == (7, old["draft_url"])
    assert saved["publication_intent"] == {"expected": old["reviewed_sha"], "sha": scm.remote}
    assert saved["repair"] and len(saved["repairs"]) == 1

    calls, wire.reply = list(agents.calls), {}
    delivery = restart(delivery)
    resumed = submit(delivery)
    assert resumed["status"] == "published" and resumed["draft_url"] == wire.draft()[wire.link], resumed
    assert "publication_intent" not in resumed and len(resumed["repairs"]) == 1
    assert agents.calls == calls and scm.pushes == 2 and wire.writes == [wire.update] * 2


@pytest.mark.parametrize("expected", [7, None])
def test_revoked_gitlab_token_cannot_write_metadata_without_a_push(gitlab_wire, expected):
    gitlab_wire.token["revoked"] = True
    if expected is None:
        gitlab_wire.listed = []
    refused(gitlab_wire, "GitLabPublicationUnverified", expected=expected)
    assert gitlab_wire.writes == []


def test_lost_update_reply_is_repeated_only_on_the_recorded_draft(wire):
    wire.lost = URLError("lost reply")
    refused(wire, "SCMFailed")
    assert wire.publish().body == BODY
    assert wire.writes == [wire.update] * 2


def test_first_publication_still_creates_without_a_recorded_number(wire):
    wire.listed = []
    assert wire.publish(expected=None).number == 7
    assert wire.writes == [("POST", wire.collection)]


@pytest.mark.parametrize("race", ["missing", "replacement", "response-number"])
def test_gitlab_feedback_repair_never_creates_or_adopts_another_draft(delivery, gitlab_wire, race):
    cfg, store, scm, agents, _ = delivery
    cfg.projects["demo"].scm = "gitlab"
    scm.canonical_repo = API + "/projects/42"
    scm.repo_aliases = {"owner/repo", scm.canonical_repo}
    old = publish(delivery)
    scm.findings = [finding(delivery)]
    repair(delivery)
    if race == "missing":
        gitlab_wire.listed = []
    elif race == "replacement":
        gitlab_wire.listed = [gitlab_wire.draft(8)]
    else:
        gitlab_wire.reply = {"number": 8}

    def real_publish(issue, base, branch, sha, body, **kwargs):
        gitlab_wire.sha = sha
        return gitlab_wire.scm.publish(issue, base, branch, sha, body, **kwargs)

    scm.publish = real_publish
    result = submit(delivery)
    assert result["error_code"] == "DraftMismatch", result
    assert gitlab_wire.writes == ([gitlab_wire.update] if race == "response-number" else [])
    saved = store.delivery(old["job_id"])
    assert (saved["draft_number"], saved["draft_url"]) == (7, old["draft_url"])
    assert saved["publication_intent"]["sha"] == scm.remote and len(saved["repairs"]) == 1
    calls = list(agents.calls)
    gitlab_wire.listed, gitlab_wire.reply = None, {}
    delivery = restart(delivery)
    resumed = submit(delivery)
    assert resumed["status"] == "published", resumed
    assert resumed["draft_number"] == 7 and len(resumed["repairs"]) == 1
    assert agents.calls == calls and scm.pushes == 2
    assert set(gitlab_wire.writes) == {gitlab_wire.update}


@pytest.mark.parametrize("number", ["absent", None, 0, True, "7"])
@pytest.mark.parametrize("remote_draft", [True, False])
def test_published_record_without_a_valid_number_blocks_all_writes(delivery, number, remote_draft):
    _, store, scm, agents, _ = delivery
    old = publish(delivery)
    saved = store.delivery(old["job_id"])
    saved.update(status="blocked", error_code="RuntimeError", error="interrupted",
                 publication_intent={"expected": None, "sha": old["reviewed_sha"]})
    if number == "absent":
        saved.pop("draft_number")
    else:
        saved["draft_number"] = number
    store.save_delivery(old["job_id"], saved)
    if not remote_draft:
        scm.draft = None
    calls = list(agents.calls)
    result = submit(delivery)
    assert result["error_code"] == "DraftMismatch", result
    assert result.get("draft_number", "absent") is number or result["draft_number"] == number
    assert result["publication_intent"] == saved["publication_intent"]
    assert (scm.pushes, scm.creates, scm.updates) == (1, 1, 0) and agents.calls == calls


@pytest.mark.parametrize("change", [{"number": 8}, {"draft": False}, {"open": False}])
@pytest.mark.parametrize("boundary", ["before-push", "after-push"])
def test_draft_change_around_push_keeps_the_recorded_draft_and_resumes(delivery, monkeypatch, boundary, change):
    _, store, scm, agents, _ = delivery
    old = publish(delivery)
    scm.findings = [finding(delivery)]
    repair(delivery)
    save, push = store.save_delivery, scm.push

    def drift():
        scm.draft = replace(scm.draft, **change)

    if boundary == "before-push":
        # The early check has passed once the intent is durable; only the push guard can see this.
        def saving(job_id, data, **kwargs):
            save(job_id, data, **kwargs)
            if data.get("publication_intent") and scm.draft.number == 7 and scm.draft.draft and scm.draft.open:
                drift()
        monkeypatch.setattr(store, "save_delivery", saving)
    else:
        def pushing(*args):
            push(*args)
            drift()
        monkeypatch.setattr(scm, "push", pushing)
    result = submit(delivery)
    assert result["error_code"] == "DraftMismatch", result
    assert scm.pushes == (1 if boundary == "before-push" else 2)
    assert scm.updates == 0 and scm.creates == 1
    saved = store.delivery(old["job_id"])
    sha = saved["reviewed_sha"]
    assert saved["publication_intent"] == {"expected": old["reviewed_sha"], "sha": sha}
    assert scm.remote == (old["reviewed_sha"] if boundary == "before-push" else sha)
    assert (saved["draft_number"], saved["draft_url"]) == (7, old["draft_url"])

    monkeypatch.undo()
    scm.draft = replace(scm.draft, number=7, draft=True, open=True)
    calls = list(agents.calls)
    delivery = restart(delivery)
    resumed = submit(delivery)
    assert resumed["status"] == "published" and resumed["reviewed_sha"] == sha, resumed
    assert agents.calls == calls and len(resumed["repairs"]) == 1
    assert (scm.pushes, scm.creates, scm.updates) == (2, 1, 1)


def test_delivery_rejects_another_number_from_any_scm_implementation(delivery, monkeypatch):
    _, store, scm, _, _ = delivery
    old = publish(delivery)
    scm.findings = [finding(delivery)]
    repair(delivery)
    original = scm.publish
    monkeypatch.setattr(scm, "publish", lambda *a, **kw: replace(original(*a, **kw), number=8))
    assert submit(delivery)["error_code"] == "DraftMismatch"
    saved = store.delivery(old["job_id"])
    assert saved["draft_number"] == 7 and saved["repair"] and saved["publication_intent"]


def test_lost_metadata_reply_resumes_on_the_same_draft(delivery, monkeypatch):
    _, store, scm, agents, _ = delivery
    old = publish(delivery)
    scm.findings = [finding(delivery)]
    repair(delivery)
    original = scm.publish

    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise StageBlocked("lost reply", "SCMFailed")

    monkeypatch.setattr(scm, "publish", lost)
    assert submit(delivery)["error_code"] == "SCMFailed"
    saved = store.delivery(old["job_id"])
    assert saved["publication_intent"]["sha"] == scm.remote and saved["repair"]
    monkeypatch.undo()
    calls = list(agents.calls)
    delivery = restart(delivery)
    resumed = submit(delivery)
    assert resumed["status"] == "published" and resumed["draft_number"] == 7
    assert agents.calls == calls and len(resumed["repairs"]) == 1
    assert (scm.pushes, scm.creates, scm.updates) == (2, 1, 2)


def fail_settlement(store, monkeypatch, commit, unreadable=False):
    """Lose the reply to the save that settles the repair, before or after its commit."""
    save, read, state = store.save_delivery, store.delivery, {"tripped": False}

    def saving(job_id, data, **kwargs):
        settling = (data["status"] == "published" and "publication_intent" not in data
                    and data.get("repairs") and "repair" not in data)
        if settling and not state["tripped"]:
            state["tripped"] = True
            if commit:
                save(job_id, data, **kwargs)
            raise RuntimeError("lost save acknowledgement")
        return save(job_id, data, **kwargs)

    def reading(job_id):
        if unreadable and state["tripped"]:
            raise RuntimeError("state is unreadable")
        return read(job_id)

    monkeypatch.setattr(store, "save_delivery", saving)
    monkeypatch.setattr(store, "delivery", reading)
    return state


@pytest.mark.parametrize("commit", [False, True])
def test_uncertain_settlement_keeps_durable_state_then_finishes_handoff(handoff, monkeypatch, commit):
    old = submit(handoff)
    _, store, scm, agents, _ = handoff
    scm.findings = [finding(handoff)]
    repair(handoff)
    state = fail_settlement(store, monkeypatch, commit)
    result = submit(handoff)
    assert state["tripped"] and result["status"] == "blocked" and result["error_code"] == "RuntimeError", result
    saved = store.delivery(old["job_id"])
    receipt = next(iter(saved["feedback_receipts"].values()))
    sha = scm.remote
    assert saved["draft_number"] == 7 and len(saved["repairs"]) == 1
    if commit:
        assert "repair" not in saved and "publication_intent" not in saved
        assert receipt["status"] == "repaired"
        assert (saved["repairs"][0]["status"], saved["repairs"][0]["sha"]) == ("published", sha)
    else:
        assert saved["repair"]["receipt"] == saved["repairs"][0]["receipt"]
        assert saved["publication_intent"] == {"expected": old["reviewed_sha"], "sha": sha}
        assert receipt["status"] == "confirmed"
    assert not [call for call in scm.status_calls if call[0] == sha]

    monkeypatch.undo()
    calls = list(agents.calls)
    handoff = restart(handoff)
    resumed = submit(handoff)
    assert resumed["status"] == "published", resumed
    assert "repair" not in resumed and "publication_intent" not in resumed
    assert next(iter(resumed["feedback_receipts"].values()))["status"] == "repaired"
    assert agents.calls == calls and len(resumed["repairs"]) == 1
    assert scm.pushes == 2 and scm.creates == 1 and scm.draft.number == 7
    assert [call[1:3] for call in scm.status_calls if call[0] == sha] == [
        ("software-factory/tests", "success"), ("software-factory/review", "success")]


@pytest.mark.parametrize("commit", [False, True])
def test_unreadable_settlement_records_no_outcome(delivery, monkeypatch, commit):
    old = publish(delivery)
    _, store, scm, _, _ = delivery
    scm.findings = [finding(delivery)]
    repair(delivery)
    fail_settlement(store, monkeypatch, commit, unreadable=True)
    with pytest.raises(StateReconciliationError, match="publication settlement"):
        submit(delivery)
    monkeypatch.undo()
    saved = store.delivery(old["job_id"])
    assert saved["error_code"] is None
    assert ("publication_intent" in saved) is ("repair" in saved) is (not commit)
