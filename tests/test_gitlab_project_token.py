"""Project-token proof and trusted push contract; no live GitLab or credentials."""

import base64
import copy
import io
import urllib.error

import pytest

from oh_factory.errors import StageBlocked
from oh_factory.gitlab import GitLab
from test_delivery import delivery  # noqa: F401
from test_gitlab import API, REPO, PROJECT, BRANCH, issue_json, verified_checkout, unprepared_delivery  # noqa: F401

TOKEN = {"id": 91, "user_id": 72, "active": True, "revoked": False,
         "expires_at": "2999-01-01", "scopes": ["api", "write_repository"]}


@pytest.fixture
def scoped_token(monkeypatch):
    source_env = {"TOKEN": "fixture-project-secret"}
    adapter = GitLab(REPO, "TOKEN", API, env=source_env)
    adapter._project_data = dict(PROJECT)
    records = {"/personal_access_tokens/self": copy.deepcopy(TOKEN),
               "/projects/42/access_tokens/91": {**copy.deepcopy(TOKEN), "access_level": 40},
               "/projects/42": dict(PROJECT)}
    calls = []

    def request(method, path, **kwargs):
        assert method == "GET"
        assert adapter.transport.headers == {"PRIVATE-TOKEN": "fixture-project-secret"}
        calls.append(path)
        value = records[path]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)

    monkeypatch.setattr(adapter.transport, "request", request)
    return adapter, records, calls, source_env


def test_verified_token_push_uses_numeric_refresh_and_trusted_git(scoped_token, monkeypatch, tmp_path):
    adapter, records, calls, source_env = scoped_token
    records["/projects/42"]["http_url_to_repo"] = "https://gitlab.example/prefix/renamed/repo.git"
    source_env["TOKEN"] = "later-broad-token"  # Verification and push use the captured secret.
    git_calls = []
    monkeypatch.setattr("oh_factory.scm.git", lambda cwd, *args, env: git_calls.append((cwd, args, env)))
    monkeypatch.setattr(adapter, "_push", lambda cwd, *args, env: git_calls.append((cwd, args, env)))
    adapter.push(tmp_path, BRANCH, "reviewed-sha", "expected-sha")
    assert calls == ["/personal_access_tokens/self", "/projects/42/access_tokens/91", "/projects/42"]
    assert [args[0] for _, args, _ in git_calls] == ["bundle", "init", "fetch", "push"]
    cwd, args, env = git_calls[-1]
    assert cwd != tmp_path and cwd.name == "repo.git"
    assert args == ("push", f"--force-with-lease=refs/heads/{BRANCH}:expected-sha",
                    records["/projects/42"]["http_url_to_repo"], f"reviewed-sha:refs/heads/{BRANCH}")
    assert env["GIT_CONFIG_VALUE_0"] == "AUTHORIZATION: basic " + base64.b64encode(
        b"oauth2:fixture-project-secret").decode()
    assert env["GIT_CONFIG_VALUE_1"] == "false"
    assert all("GIT_CONFIG_VALUE_0" not in env for _, _, env in git_calls[:-1])
    assert adapter.canonical_repo == API + "/projects/42"


@pytest.mark.parametrize("record", ["/personal_access_tokens/self", "/projects/42/access_tokens/91"])
@pytest.mark.parametrize("patch", [
    {"active": False}, {"active": "true"}, {"revoked": True}, {"revoked": None},
    {"expires_at": "2000-01-01"}, {"expires_at": "bad"}, {"expires_at": 123},
    {"scopes": ["api"]}, {"scopes": ["write_repository"]}, {"scopes": "api write_repository"},
    {"scopes": ["api", "write_repository", {}]}, {"id": True}, {"user_id": True},
])
def test_incomplete_or_inactive_token_never_starts_git(scoped_token, monkeypatch, tmp_path, record, patch):
    adapter, records, _, _ = scoped_token
    records[record].update(patch)
    monkeypatch.setattr("oh_factory.scm.git", lambda *a, **k: pytest.fail("unverified token reached Git"))
    with pytest.raises(StageBlocked) as error:
        adapter.push(tmp_path, BRANCH, "reviewed", None)
    assert error.value.code == "GitLabPublicationUnverified"
    assert "fixture-project-secret" not in str(error.value)


@pytest.mark.parametrize("patch", [{"id": 92}, {"user_id": 73}, {"access_level": 30},
                                   {"access_level": "40"}, {"access_level": True}])
def test_project_record_must_match_actual_token_and_role(scoped_token, patch):
    adapter, records, _, _ = scoped_token
    records["/projects/42/access_tokens/91"].update(patch)
    with pytest.raises(StageBlocked, match="verified active project access token"):
        adapter.require_safe_publication()


@pytest.mark.parametrize("kind", ["broad-pat", "group-token", "other-project", "developer", "expired"])
def test_unprovable_token_cannot_fall_back_to_path_or_membership(scoped_token, monkeypatch, tmp_path, kind):
    adapter, records, calls, _ = scoped_token
    code = 401 if kind == "expired" else 403 if kind == "developer" else 404
    records["/projects/42/access_tokens/91"] = urllib.error.HTTPError(
        "https://gitlab.example/fixture-project-secret", code, "fixture-project-secret", {},
        io.BytesIO(b"fixture-project-secret"))
    monkeypatch.setattr("oh_factory.scm.git", lambda *a, **k: pytest.fail("unverified token reached Git"))
    with pytest.raises(StageBlocked) as error:
        adapter.push(tmp_path, BRANCH, "reviewed", None)
    assert calls == ["/personal_access_tokens/self", "/projects/42/access_tokens/91"]
    assert "fixture-project-secret" not in str(error.value)


def test_admission_proof_is_rechecked_before_push(scoped_token, monkeypatch, tmp_path):
    adapter, records, calls, _ = scoped_token
    adapter.require_safe_publication()
    records["/personal_access_tokens/self"]["revoked"] = True
    monkeypatch.setattr("oh_factory.scm.git", lambda *a, **k: pytest.fail("revoked token reached Git"))
    with pytest.raises(StageBlocked, match="verified active project access token"):
        adapter.push(tmp_path, BRANCH, "reviewed", None)
    assert calls.count("/personal_access_tokens/self") == 2
    assert "/projects/42" not in calls


def test_bound_project_response_cannot_retarget_push(scoped_token, monkeypatch, tmp_path):
    adapter, records, _, _ = scoped_token
    records["/projects/42"]["id"] = 82
    monkeypatch.setattr("oh_factory.scm.git", lambda *a, **k: pytest.fail("wrong project reached Git"))
    with pytest.raises(StageBlocked) as error:
        adapter.push(tmp_path, BRANCH, "reviewed", None)
    assert error.value.code == "SourceMismatch"
    assert adapter.canonical_repo == API + "/projects/42"


def test_receive_pack_denial_never_retries_with_another_credential(scoped_token, monkeypatch, tmp_path):
    adapter, _, calls, _ = scoped_token
    pushes = []

    def git(cwd, *args, env):
        if args[0] == "push":
            pushes.append((args, env))
            # Contract probe for GitLab denying this project's token at a reused URL.
            raise StageBlocked("git push failed (exit 128)", "GitFailed")

    monkeypatch.setattr("oh_factory.scm.git", git)
    monkeypatch.setattr(adapter, "_push", git)
    with pytest.raises(StageBlocked, match="git push failed"):
        adapter.push(tmp_path, BRANCH, "reviewed", "shared-sha")
    assert len(pushes) == 1
    assert calls == ["/personal_access_tokens/self", "/projects/42/access_tokens/91", "/projects/42"]


def test_verified_token_admits_delivery_through_existing_gates(scoped_token, delivery, monkeypatch):
    from oh_factory.coordinator import Coordinator
    from oh_factory.scm import Draft

    adapter, records, calls, _ = scoped_token
    cfg, store, local, agents, _ = delivery
    project = cfg.projects["demo"]
    project.scm, project.repo, project.gitlab_api_url, project.publication = "gitlab", REPO, API, "enabled"
    records["/projects/42/issues/3"] = issue_json()
    monkeypatch.setattr(adapter, "checkout", verified_checkout(adapter, local.checkout))
    monkeypatch.setattr(adapter, "remote_head", local.remote_head)
    pushes = []

    def trusted_push(*args):
        adapter.require_safe_publication()
        pushes.append(args)
        local.push(*args)

    monkeypatch.setattr(adapter, "push", trusted_push)
    monkeypatch.setattr(adapter, "find_draft", lambda _: None)
    monkeypatch.setattr(adapter, "publish", lambda issue, base, branch, sha, body, **kwargs: Draft(
        7, "https://gitlab.example/prefix/group/team/repo/-/merge_requests/7",
        REPO, REPO, base, branch, sha, body))
    coordinator = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    result = coordinator.submit("demo", 3, adapter)
    assert result["status"] == "published", result
    assert result["destination"] == API + "/projects/42"
    assert len(pushes) == 1 and pushes[0][2] == result["reviewed_sha"] == result["checks"]["sha"]
    assert agents.calls == ["planner", "plan_reviewer", "implementer", "diff_reviewer"]
    assert calls.count("/personal_access_tokens/self") >= 2


def test_token_self_redirect_cannot_substitute_identity(monkeypatch):
    import urllib.request
    import urllib.response
    from email.message import Message
    from oh_factory._vendor import gitlab as upstream

    calls = []

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            calls.append(req)
            headers = Message()
            headers["Location"] = API + "/personal_access_tokens/91"
            response = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, 302)
            response.msg = "Found"
            return response

    opener = urllib.request.build_opener(upstream._OriginRedirect(), HTTPS())
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    adapter = GitLab(REPO, "TOKEN", API, env={"TOKEN": "fixture-project-secret"})
    with pytest.raises(StageBlocked) as error:
        adapter.require_safe_publication()
    assert len(calls) == 1
    assert error.value.code == "SCMFailed" and "fixture-project-secret" not in str(error.value)


@pytest.mark.parametrize("change", ["missing", "project", "branch", "sha"])
def test_saved_checkout_requires_original_numeric_receipt(unprepared_delivery, monkeypatch, change):
    cfg, store, adapter, agents, coordinator, state = unprepared_delivery
    job = store.db.execute("SELECT job_id FROM deliveries").fetchone()[0]
    saved = store.delivery(job)
    original_sha = saved["base_sha"]
    original_stages = store.stages(job)
    original_history = {row.stage: [dict(a) for a in store.attempt_log(job, row.stage)]
                        for row in original_stages}
    if change == "missing":
        saved.pop("checkout_source")
    else:
        field, value = {"project": ("destination", API + "/projects/82"),
                        "branch": ("base", "different"), "sha": ("sha", "0" * 40)}[change]
        saved["checkout_source"][field] = value
    store.save_delivery(job, saved)
    monkeypatch.setattr(adapter, "checkout", lambda *a: pytest.fail("legacy work must not be replaced"))
    before = list(agents.calls)
    coordinator.store.close()
    from oh_factory.state import StateStore
    coordinator.store = StateStore(cfg.state_db)
    try:
        result = coordinator.submit("demo", 3)
        assert result["error_code"] == "CheckoutSourceUnverified"
        assert result["base_sha"] == original_sha and agents.calls == before
        assert coordinator.store.stages(job) == original_stages
        for stage, history in original_history.items():
            assert [dict(a) for a in coordinator.store.attempt_log(job, stage)] == history
    finally:
        coordinator.store.close()


@pytest.mark.parametrize("change", ["missing", "project", "branch", "sha", None])
def test_feature_merge_requires_checkout_receipt_after_reopen(unprepared_delivery, change):
    from oh_factory.coordinator import Coordinator
    from oh_factory.feature import FeatureFactory
    from oh_factory.state import StateStore

    cfg, store, adapter, agents, coordinator, state = unprepared_delivery
    factory = FeatureFactory(coordinator)
    factory.import_spec("receipt", {"project": "demo", "approved": True,
                                   "tasks": [{"key": "a", "repo": REPO, "issue": 3}]})
    saved = store.delivery("demo:issue-3")
    if change == "missing":
        saved.pop("checkout_source")
    elif change:
        field, value = {"project": ("destination", API + "/projects/82"),
                        "branch": ("base", "different"), "sha": ("sha", "0" * 40)}[change]
        saved["checkout_source"][field] = value
    store.save_delivery("demo:issue-3", saved)
    state["record"].update(state="merged", draft=False)
    state.update(ready=True, labels=[])
    previous_calls = list(agents.calls)
    store.close()
    from contextlib import closing
    with closing(StateStore(cfg.state_db)) as reopened:
        restarted = Coordinator(cfg, reopened, agents.factory, skip_preflight=True, scms={"demo": adapter})
        result = FeatureFactory(restarted).tick("receipt")
        if change:
            assert result.get("error_code") == "CheckoutSourceUnverified"
            assert result["tasks"]["a"]["status"] != "merged"
            with pytest.raises(StageBlocked, match="checkout"):
                FeatureFactory(restarted)._merged(restarted.issue_identity("demo", 3))
        else:
            assert result["status"] == "completed"
        assert agents.calls == previous_calls
        assert reopened.delivery("demo:issue-3") == saved


def test_verified_project_token_keeps_real_bundle_sha(scoped_token, monkeypatch, tmp_path):
    from oh_factory.scm import git
    from test_delivery import FakeSCM

    adapter, _, _, _ = scoped_token
    workspace = tmp_path / "workspace"
    FakeSCM().checkout(workspace, "main", BRANCH)
    sha, calls = git(workspace, "rev-parse", "HEAD"), []

    def push(path, *args, env):
        assert path != workspace
        assert git(path, "rev-parse", "FETCH_HEAD", env=adapter.agent_env) == sha
        assert args == ("push", f"--force-with-lease=refs/heads/{BRANCH}:",
                        PROJECT["http_url_to_repo"], f"{sha}:refs/heads/{BRANCH}")
        assert env["GIT_CONFIG_VALUE_1"] == "false" and env["GIT_ALLOW_PROTOCOL"] == "https"
        calls.append(args)

    monkeypatch.setattr(adapter, "_push", push)
    adapter.push(workspace, BRANCH, sha, None)
    assert len(calls) == 1
