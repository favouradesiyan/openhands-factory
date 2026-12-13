"""Real local Git probes for publisher configuration and checkout source identity."""

import os
import subprocess

import pytest

from oh_factory.errors import StageBlocked
from oh_factory.gitlab import GitLab
from oh_factory.scm import GitHub, git
from test_delivery import delivery  # noqa: F401
from test_gitlab import API, REPO, PROJECT, BRANCH


def repository(path, text):
    path.mkdir()
    git(path, "init", "-b", "main")
    (path / "README").write_text(text)
    git(path, "add", "README")
    git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "test: base")
    return git(path, "rev-parse", "HEAD")


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_real_git_ignores_global_system_and_environment_overrides(tmp_path, provider):
    repository(tmp_path / "repo", "source")
    malicious = tmp_path / "malicious.gitconfig"
    host = "github.com" if provider == "github" else "gitlab.example"
    malicious.write_text(f'[url "ssh://wrong.invalid/"]\n pushInsteadOf = https://{host}/\n'
                         f'[http "https://{host}/"]\n followRedirects = true\n')
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(malicious), "GIT_CONFIG_SYSTEM": str(malicious),
           "GIT_CONFIG_PARAMETERS": f"'http.https://{host}/.followRedirects=true'",
           "SSH_ASKPASS": "/untrusted/askpass"}
    adapter = (GitHub("owner/repo", "TOKEN", env={"TOKEN": "fixture"}, agent_env=env) if provider == "github"
               else GitLab(REPO, "TOKEN", API, env={"TOKEN": "fixture"}, agent_env=env))
    url = adapter.remote if provider == "github" else PROJECT["http_url_to_repo"]
    git(tmp_path / "repo", "remote", "add", "origin", url)
    assert git(tmp_path / "repo", "remote", "get-url", "--push", "origin", env=adapter._git_env()) == url
    assert git(tmp_path / "repo", "config", "--get-urlmatch", "http.followRedirects", url,
               env=adapter._git_env()) == "false"
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_EXEC_PATH", "GIT_SSH_COMMAND", "SSH_ASKPASS"):
        assert key not in adapter._git_env()


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_real_git_rejects_non_https_even_if_local_url_is_rewritten(tmp_path, provider):
    repo = tmp_path / "repo"
    sha = repository(repo, "source")
    adapter = (GitHub("owner/repo", "TOKEN", env={"TOKEN": "fixture"}, agent_env=dict(os.environ)) if provider == "github"
               else GitLab(REPO, "TOKEN", API, env={"TOKEN": "fixture"}, agent_env=dict(os.environ)))
    url = adapter.remote if provider == "github" else PROJECT["http_url_to_repo"]
    # --dry-run must still reject transport selection before invoking SSH or a network helper.
    result = subprocess.run(["git", "-c", f"url.ssh://wrong.invalid/.pushInsteadOf={url}",
                             "push", "--dry-run", url, f"{sha}:refs/heads/test"],
                            cwd=repo, env={**adapter._git_env(), "GIT_SSH_COMMAND": "false"},
                            text=True, capture_output=True, timeout=10)
    assert result.returncode != 0 and "transport 'ssh' not allowed" in result.stderr


@pytest.mark.parametrize("replacement", [False, True])
def test_checkout_compares_real_fetched_head_to_numeric_project_base(tmp_path, monkeypatch, replacement):
    original, other = tmp_path / "original", tmp_path / "replacement"
    expected = repository(original, "approved project")
    repository(other, "unrelated project")
    adapter = GitLab(REPO, "TOKEN", API, env={"TOKEN": "fixture"}, agent_env=dict(os.environ))
    adapter._project_data = dict(PROJECT)
    reads = []

    def api(path, **kwargs):
        reads.append((path, kwargs))
        assert path == "/projects/42/repository/branches"
        return [{"name": "main", "commit": {"id": expected}}]

    monkeypatch.setattr(adapter, "_api", api)

    def local_git(path, *args, env):
        if args[0] == "fetch":
            # Only the HTTPS network transport is replaced with an actual credential-free local fetch.
            return git(path, "fetch", "--no-tags", str(other if replacement else original), "refs/heads/main")
        return git(path, *args, env=env)

    monkeypatch.setattr("oh_factory.scm.git", local_git)
    workspace = tmp_path / "checkout"
    if replacement:
        with pytest.raises(StageBlocked) as error:
            adapter.checkout(workspace, "main", BRANCH)
        assert error.value.code == "SourceMismatch"
    else:
        assert adapter.checkout(workspace, "main", BRANCH) == {
            "destination": API + "/projects/42", "base": "main", "sha": expected}
    assert len(reads) == 1 and reads[0][1]["params"] == {"search": "main"}


def test_delivery_uses_verified_git_environment_through_resume(delivery, tmp_path, monkeypatch):
    from contextlib import closing
    from oh_factory.coordinator import Coordinator
    from oh_factory.state import StateStore
    from test_gitlab import issue_json

    cfg, store, _, agents, _ = delivery
    project = cfg.projects["demo"]
    project.scm, project.repo, project.gitlab_api_url = "gitlab", REPO, API
    project.checks.append('test -z "$GIT_DIR" && test "$GIT_CONFIG_GLOBAL" = /dev/null')
    original, runner = tmp_path / "source", tmp_path / "runner"
    expected = repository(original, "source base")
    runner_head = repository(runner, "runner repo")
    assert runner_head != expected
    monkeypatch.setenv("GIT_DIR", str(runner / ".git"))

    def factory(name, profile, env):
        assert "GIT_DIR" not in env and "GIT_DIR" not in os.environ
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        return agents.factory(name, profile, env)

    coordinator = Coordinator(cfg, store, factory, env={"PUBLISHER_SECRET": "fixture"}, skip_preflight=True)
    adapter = GitLab(REPO, "PUBLISHER_SECRET", API, coordinator.publisher_env, coordinator.agent_env)
    adapter._project_data = PROJECT

    def api(path, **kwargs):
        if path == "/projects/42/repository/branches":
            return [{"name": "main", "commit": {"id": expected}}]
        assert path == "/projects/42/issues/3"
        return issue_json()

    monkeypatch.setattr(adapter, "_api", api)

    def local_git(path, *args, env):
        if args[0] == "fetch":
            return git(path, "fetch", "--no-tags", str(original), "refs/heads/main", env=adapter.agent_env)
        return git(path, *args, env=env)

    monkeypatch.setattr("oh_factory.scm.git", local_git)
    first = coordinator.submit("demo", 3, adapter)
    assert first["base_sha"] == first["checkout_source"]["sha"] == expected
    assert first["status"] == "dry-run", first
    assert git(runner, "rev-parse", "HEAD", env=adapter.agent_env) == runner_head
    previous_calls = list(agents.calls)
    monkeypatch.delenv("GIT_DIR")
    store.close()
    with closing(StateStore(cfg.state_db)) as reopened:
        restarted = Coordinator(cfg, reopened, factory, skip_preflight=True, scms={"demo": adapter})
        result = restarted.submit("demo", 3)
        assert result["status"] == "dry-run"
        assert result["base_sha"] == expected and agents.calls == previous_calls


def test_delivery_does_not_save_unverified_base(delivery, monkeypatch):
    cfg, store, scm, agents, coordinator = delivery
    cfg.projects["demo"].scm = "gitlab"
    scm.canonical_repo = API + "/projects/42"
    scm.repo_aliases = {cfg.projects["demo"].repo, scm.canonical_repo}
    checkout = scm.checkout

    def mismatched_receipt(*args):
        receipt = checkout(*args)
        return {**receipt, "sha": "0" * 40}

    monkeypatch.setattr(scm, "checkout", mismatched_receipt)
    result = coordinator.submit("demo", 3, scm)
    assert result["error_code"] == "CheckoutSourceUnverified"
    assert "base_sha" not in result and "checkout_source" not in result
    assert agents.calls == []


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_fallback_baseline_and_reset_use_workspace_environment(delivery, tmp_path, monkeypatch, provider):
    from oh_factory.coordinator import Coordinator

    cfg, store, _, agents, _ = delivery
    cfg.projects["demo"].scm = provider
    workspace, runner = tmp_path / "reset-work", tmp_path / "reset-runner"
    expected = repository(workspace, "approved base")
    runner_sha = repository(runner, "runner base")
    monkeypatch.setenv("GIT_DIR", str(runner / ".git"))
    coordinator = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    store.seed_job("reset", "demo", "fixture", [
        {"stage": "implementer", "role": "implementer", "profile": "implementer", "model": "test"}])
    coordinator._baseline("reset", "implementer", workspace, restore=False)
    assert store.db.execute("SELECT sha FROM stage_baselines WHERE job_id='reset'").fetchone()[0] == expected
    (workspace / "partial.txt").write_text("discard this failed attempt")
    assert coordinator._baseline("reset", "implementer", workspace, restore=True)
    assert not (workspace / "partial.txt").exists()
    env = coordinator.project_environment("demo")
    assert git(workspace, "rev-parse", "HEAD", env=env) == expected
    assert git(runner, "rev-parse", "HEAD", env=env) == runner_sha
