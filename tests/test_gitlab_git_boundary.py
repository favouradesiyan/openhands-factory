"""Real local Git probes for publisher configuration and checkout source identity."""

import os
import subprocess

import pytest

from oh_factory.errors import StageBlocked
from oh_factory.gitlab import GitLab
from oh_factory.scm import git
from test_gitlab import API, REPO, PROJECT, BRANCH


def repository(path, text):
    path.mkdir()
    git(path, "init", "-b", "main")
    (path / "README").write_text(text)
    git(path, "add", "README")
    git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "test: base")
    return git(path, "rev-parse", "HEAD")


def test_real_git_ignores_global_system_and_environment_overrides(tmp_path):
    repository(tmp_path / "repo", "source")
    malicious = tmp_path / "malicious.gitconfig"
    malicious.write_text('[url "ssh://wrong.invalid/"]\n pushInsteadOf = https://gitlab.example/\n'
                         '[http "https://gitlab.example/prefix/"]\n followRedirects = true\n')
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(malicious), "GIT_CONFIG_SYSTEM": str(malicious),
           "GIT_CONFIG_PARAMETERS": "'http.https://gitlab.example/prefix/.followRedirects=true'",
           "SSH_ASKPASS": "/untrusted/askpass"}
    adapter = GitLab(REPO, "TOKEN", API, env={"TOKEN": "fixture"}, agent_env=env)
    url = PROJECT["http_url_to_repo"]
    git(tmp_path / "repo", "remote", "add", "origin", url)
    assert git(tmp_path / "repo", "remote", "get-url", "--push", "origin", env=adapter._git_env()) == url
    assert git(tmp_path / "repo", "config", "--get-urlmatch", "http.followRedirects", url,
               env=adapter._git_env()) == "false"
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_EXEC_PATH", "GIT_SSH_COMMAND", "SSH_ASKPASS"):
        assert key not in adapter._git_env()


def test_real_git_rejects_non_https_even_if_local_url_is_rewritten(tmp_path):
    repo = tmp_path / "repo"
    sha = repository(repo, "source")
    adapter = GitLab(REPO, "TOKEN", API, env={"TOKEN": "fixture"}, agent_env=dict(os.environ))
    # --dry-run must still reject transport selection before invoking SSH or a network helper.
    result = subprocess.run(["git", "-c", "url.ssh://wrong.invalid/.pushInsteadOf=https://gitlab.example/",
                             "push", "--dry-run", PROJECT["http_url_to_repo"], f"{sha}:refs/heads/test"],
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
