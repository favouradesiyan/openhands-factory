"""Credential-free real Git probes for inherited configuration and publication."""

import base64
import os
from contextlib import closing

import pytest

from oh_factory.coordinator import Coordinator
from oh_factory.gitlab import GitLab
from oh_factory.scm import GitHub, git
from oh_factory.state import StateStore
from test_delivery import delivery  # noqa: F401
from test_gitlab_git_boundary import repository


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize("explicit_agent_env", [False, True])
def test_auth_overlay_follows_shared_environment_isolation(provider, explicit_agent_env):
    inherited = {"PATH": os.environ["PATH"], "SSL_CERT_FILE": "/approved/ca.pem", "JAVA_HOME": "/jdk",
                 "GIT_DIR": "/wrong/repo", "GIT_WORK_TREE": "/wrong/worktree",
                 "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraheader",
                 "GIT_CONFIG_VALUE_0": "untrusted", "GIT_CONFIG_PARAMETERS": "untrusted",
                 "GIT_EXEC_PATH": "/wrong/helpers", "GIT_SSH_COMMAND": "untrusted",
                 "GIT_ASKPASS": "untrusted", "SSH_ASKPASS": "untrusted",
                 "GH_TOKEN": "other-github-token", "GITHUB_TOKEN": "other-github-token",
                 "GH_ENTERPRISE_TOKEN": "other-enterprise-token", "GITHUB_ENTERPRISE_TOKEN": "other-enterprise-token",
                 "GITLAB_TOKEN": "other-gitlab-token", "GL_TOKEN": "other-gitlab-token"}
    kwargs = {"env": {**inherited, "PUBLISHER_SECRET": "fixture-token", "TOKEN_ALIAS": "fixture-token"}}
    if explicit_agent_env:
        kwargs["agent_env"] = {**inherited, "PUBLISHER_SECRET": "fixture-token", "TOKEN_ALIAS": "fixture-token"}
    adapter = (GitHub("owner/repo", "PUBLISHER_SECRET", **kwargs) if provider == "github" else
               GitLab("owner/repo", "PUBLISHER_SECRET", "https://gitlab.example/api/v4", **kwargs))
    env = adapter._git_env()
    for key in ("PATH", "SSL_CERT_FILE", "JAVA_HOME"):
        assert env[key] == inherited[key]
    assert "fixture-token" not in env.values()
    assert not {"PUBLISHER_SECRET", "TOKEN_ALIAS", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                "GITHUB_ENTERPRISE_TOKEN", "GITLAB_TOKEN", "GL_TOKEN"} & env.keys()
    assert not {"fixture-token", "other-github-token", "other-gitlab-token", "other-enterprise-token"} & set(adapter.agent_env.values())
    prefix = "x-access-token" if provider == "github" else "oauth2"
    host = "github.com" if provider == "github" else "gitlab.example"
    assert {key: value for key, value in env.items() if key.startswith("GIT_")} == {
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": f"http.https://{host}/.extraheader",
        "GIT_CONFIG_VALUE_0": "AUTHORIZATION: basic " + base64.b64encode(f"{prefix}:fixture-token".encode()).decode(),
        "GIT_CONFIG_KEY_1": "http.followRedirects", "GIT_CONFIG_VALUE_1": "false",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https"}
    assert "SSH_ASKPASS" not in env


@pytest.mark.parametrize("explicit_agent_env", [False, True])
def test_github_staging_ignores_inherited_repository_and_config(tmp_path, monkeypatch, explicit_agent_env):
    source, unrelated = tmp_path / "source", tmp_path / "unrelated"
    sha = repository(source, "reviewed")
    unrelated_sha = repository(unrelated, "unrelated")
    branch = "factory/issue-3"
    git(source, "branch", branch)
    marker = tmp_path / "hook-ran"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-push"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
    hook.chmod(0o700)
    config = tmp_path / "global.gitconfig"
    config.write_text(f'[url "ssh://wrong.invalid/"]\n pushInsteadOf = https://github.com/\n'
                      f'[core]\n hooksPath = {hooks}\n[credential]\n helper = !touch {marker}\n')
    git(source, "config", "core.hooksPath", str(hooks))
    git(source, "config", "credential.helper", f"!touch {marker}")
    inherited = {**os.environ, "GIT_DIR": str(unrelated / ".git"), "GIT_WORK_TREE": str(unrelated),
                 "GIT_COMMON_DIR": str(unrelated / ".git"), "GIT_INDEX_FILE": str(unrelated / ".git/index"),
                 "GIT_OBJECT_DIRECTORY": str(unrelated / ".git/objects"),
                 "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_SYSTEM": str(config),
                 "GIT_CONFIG_PARAMETERS": "'core.bare=false'", "GIT_TEMPLATE_DIR": str(hooks)}
    kwargs = {"env": {**inherited, "PUBLISHER_SECRET": "fixture-token"}}
    if explicit_agent_env:
        kwargs["agent_env"] = inherited
    adapter = GitHub("owner/repo", "PUBLISHER_SECRET", **kwargs)
    local_remote = tmp_path / "local.git"
    git(tmp_path, "init", "--bare", str(local_remote), env=adapter.agent_env)
    pushes = []
    original_push = adapter._push

    def inspect_push(path, *args, env):
        pushes.append(args)
        assert path != source and path != unrelated
        assert git(path, "rev-parse", "FETCH_HEAD", env=env) == sha
        assert git(path, "rev-parse", "--is-bare-repository", env=env) == "true"
        assert "fixture-token" not in env.values()
        # Replace only the destination/transport with a local dry-run; never contact a provider.
        original_push(path, "push", "--dry-run", str(local_remote), f"{sha}:refs/heads/{branch}",
                      env={**env, "GIT_ALLOW_PROTOCOL": "file"})

    monkeypatch.setattr(adapter, "_push", inspect_push)
    adapter.push(source, branch, sha, None)
    assert len(pushes) == 1 and pushes[0][-1] == f"{sha}:refs/heads/{branch}"
    assert git(unrelated, "rev-parse", "HEAD", env=adapter.agent_env) == unrelated_sha
    assert git(unrelated, "status", "--porcelain", env=adapter.agent_env) == ""
    assert not marker.exists()


def test_github_delivery_agents_checks_and_resume_ignore_ambient_git(delivery, tmp_path, monkeypatch):
    cfg, store, fake, agents, _ = delivery
    cfg.projects["demo"].checks.append('test -z "$GIT_DIR" && test "$GIT_CONFIG_GLOBAL" = /dev/null')
    source, unrelated = tmp_path / "source", tmp_path / "unrelated"
    expected = repository(source, "source base")
    unrelated_sha = repository(unrelated, "runner repo")
    monkeypatch.setenv("GIT_DIR", str(unrelated / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(unrelated))

    def factory(name, profile, env):
        assert "GIT_DIR" not in env and "GIT_DIR" not in os.environ
        assert "GIT_WORK_TREE" not in env and "GIT_WORK_TREE" not in os.environ
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        return agents.factory(name, profile, env)

    coordinator = Coordinator(cfg, store, factory, env={"PUBLISHER_SECRET": "fixture"}, skip_preflight=True)
    adapter = GitHub("owner/repo", "PUBLISHER_SECRET", coordinator.publisher_env, coordinator.agent_env)
    monkeypatch.setattr(adapter, "get_issue", fake.get_issue)
    monkeypatch.setattr(adapter, "find_draft", lambda branch: None)
    monkeypatch.setattr(adapter, "remote_head", lambda branch: expected if branch == "main" else None)

    def local_git(path, *args, env):
        if args[0] == "fetch":
            return git(path, "fetch", "--no-tags", str(source), "refs/heads/main", env=adapter.agent_env)
        return git(path, *args, env=env)

    monkeypatch.setattr("oh_factory.scm.git", local_git)
    first = coordinator.submit("demo", 3, adapter)
    assert first["status"] == "dry-run", first
    assert first["base_sha"] == expected
    previous_calls = list(agents.calls)
    store.close()
    with closing(StateStore(cfg.state_db)) as reopened:
        restarted = Coordinator(cfg, reopened, factory, skip_preflight=True, scms={"demo": adapter})
        assert restarted.submit("demo", 3)["status"] == "dry-run"
        assert agents.calls == previous_calls
    assert git(unrelated, "rev-parse", "HEAD", env=adapter.agent_env) == unrelated_sha
    assert git(unrelated, "status", "--porcelain", env=adapter.agent_env) == ""
