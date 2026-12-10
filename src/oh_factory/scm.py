"""Provider-neutral delivery contracts and trusted Git operations."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode

from .errors import StageBlocked


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    url: str
    labels: tuple[str, ...]
    open: bool = True


@dataclass(frozen=True)
class Draft:
    number: int
    url: str
    repo: str
    head_repo: str
    base: str
    branch: str
    sha: str
    body: str
    draft: bool = True
    open: bool = True
    merged: bool = False


@dataclass(frozen=True)
class WorkItem:
    id: str
    number: int
    namespace: str
    project: str | None
    kind: str
    title: str
    body: str
    url: str
    open: bool
    parent_id: str | None = None


class Tracker(Protocol):
    def get_work_item(self, namespace: str, number: int) -> WorkItem: ...
    def children(self, namespace: str, number: int) -> list[WorkItem]: ...


def validate_draft(draft: Draft, repo: str, base: str, branch: str, issue: Issue):
    marker = f"<!-- oh-factory issue: {issue.url} -->"
    if (draft.repo != repo or draft.head_repo != repo or draft.base != base
            or draft.branch != branch or marker not in draft.body
            or not draft.draft or not draft.open):
        raise StageBlocked("existing draft does not match this open draft delivery", "DraftMismatch")


def merged_delivery(draft, repo, base, branch, issue, sha=None):
    """A closed issue alone is never merge evidence; keep delivery ownership checks."""
    return bool(draft and draft.merged and not draft.open
                and draft.repo == repo and draft.head_repo == repo and draft.base == base
                and draft.branch == branch and (sha is None or draft.sha == sha)
                and f"<!-- oh-factory issue: {issue.url} -->" in draft.body)


class SCM(Protocol):
    def eligible_issues(self, label: str) -> list[Issue]: ...
    def get_issue(self, number: int) -> Issue: ...
    def checkout(self, workspace: Path, base: str, branch: str) -> None: ...
    def find_draft(self, branch: str) -> Draft | None: ...
    def remote_head(self, branch: str) -> str | None: ...
    def push(self, workspace: Path, branch: str, sha: str, expected: str | None) -> None: ...
    def publish(self, issue: Issue, base: str, branch: str, sha: str, body: str) -> Draft: ...
    def find_issue(self, marker: str) -> Issue | None: ...
    def create_issue(self, title: str, body: str) -> Issue: ...


def git(workspace: Path, *args: str, env=None) -> str:
    result = subprocess.run(
        ["git", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null", *args],
        cwd=workspace, env=env, text=True, capture_output=True, timeout=120,
    )
    if result.returncode:
        # Git errors can include server-provided secrets; keep them out of prompts/state.
        raise StageBlocked(f"git {args[0]} failed (exit {result.returncode})", "GitFailed")
    return result.stdout.strip()


class GitRemote:
    """Shared credential-free checkout and trusted staging for publication."""

    def checkout(self, workspace, base, branch):
        remote = self.remote
        workspace.mkdir(parents=True)
        git(workspace, "init", env=self.agent_env)
        git(workspace, "remote", "add", "origin", remote, env=self.agent_env)
        git(workspace, "fetch", "--no-tags", "origin", f"refs/heads/{base}", env=self._git_env())
        git(workspace, "switch", "-c", branch, "FETCH_HEAD", env=self.agent_env)
        git(workspace, "config", "user.name", "OpenHands Factory", env=self.agent_env)
        git(workspace, "config", "user.email", "factory@localhost", env=self.agent_env)
        # Do not let agent terminals use an ambient credential helper.
        git(workspace, "config", "credential.helper", "", env=self.agent_env)
        git(workspace, "config", "core.hooksPath", "/dev/null", env=self.agent_env)

    def push(self, workspace, branch, sha, expected):
        remote = self.remote
        # Agent-controlled git config must never execute with publisher credentials.
        with tempfile.TemporaryDirectory(prefix="oh-factory-publish-") as directory:
            staging = Path(directory)
            bundle = staging / "reviewed.bundle"
            git(workspace, "bundle", "create", str(bundle), branch, env=self.agent_env)
            git(staging, "init", "--bare", "repo.git", env=self.agent_env)
            trusted = staging / "repo.git"
            git(trusted, "fetch", str(bundle), f"refs/heads/{branch}", env=self.agent_env)
            git(trusted, "push", f"--force-with-lease=refs/heads/{branch}:{expected or ''}",
                remote, f"{sha}:refs/heads/{branch}", env=self._git_env())


class GitHub(GitRemote):
    def __init__(self, repo: str, token_env: str, env=None, agent_env=None):
        self.repo = repo
        self.env = dict(os.environ if env is None else env)
        self.token = self.env.get(token_env)
        if not self.token:
            raise StageBlocked(f"set {token_env} for GitHub access", "SCMAuthRequired")
        self.agent_env = dict(agent_env) if agent_env is not None else {
            k: v for k, v in self.env.items() if k not in (token_env, "GH_TOKEN", "GITHUB_TOKEN")
            and v != self.token and not k.startswith("GIT_CONFIG_")
        }
        self.env["GH_TOKEN"] = self.token
        self.env["GH_PROMPT_DISABLED"] = "1"
        self.remote = f"https://github.com/{repo}.git"

    def _api(self, path, method="GET", data=None, pages=False):
        command = ["gh", "api", "--hostname", "github.com", path, "--method", method]
        if pages:
            command += ["--paginate", "--slurp"]
        if data is not None:
            command += ["--input", "-"]
        try:
            result = subprocess.run(command, input=json.dumps(data) if data is not None else None,
                                    text=True, capture_output=True, env=self.env, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            raise StageBlocked("GitHub request could not run; check gh and connectivity", "SCMFailed") from None
        if result.returncode:
            raise StageBlocked(f"GitHub {method} failed (exit {result.returncode})", "SCMFailed")
        return json.loads(result.stdout)

    @staticmethod
    def _issue(data):
        return Issue(data["number"], data["title"], data["body"] or "", data["html_url"],
                     tuple(l["name"] for l in data["labels"]), data["state"] == "open")

    def eligible_issues(self, label):
        query = urlencode({"state": "open", "labels": label, "per_page": 100})
        pages = self._api(f"repos/{self.repo}/issues?{query}", pages=True)
        return [self._issue(i) for page in pages for i in page if "pull_request" not in i]

    def get_issue(self, number):
        data = self._api(f"repos/{self.repo}/issues/{number}")
        if "pull_request" in data:
            raise StageBlocked("source must be an issue", "IneligibleIssue")
        return self._issue(data)

    def find_issue(self, marker):
        pages = self._api(f"repos/{self.repo}/issues?state=all&per_page=100", pages=True)
        matches = [self._issue(i) for page in pages for i in page
                   if "pull_request" not in i and marker in (i["body"] or "")]
        if len(matches) > 1:
            raise StageBlocked("multiple issues match the feature task marker", "FeatureConflict")
        return matches[0] if matches else None

    def create_issue(self, title, body):
        # Created children are deliberately unlabeled until a maintainer admits them.
        return self._issue(self._api(f"repos/{self.repo}/issues", "POST", {"title": title, "body": body}))

    @staticmethod
    def _draft(p):
        return Draft(p["number"], p["html_url"], p["base"]["repo"]["full_name"],
                     p["head"]["repo"]["full_name"] if p["head"]["repo"] else "",
                     p["base"]["ref"], p["head"]["ref"], p["head"]["sha"],
                     p["body"] or "", p["draft"], p["state"] == "open", bool(p.get("merged_at")))

    def find_draft(self, branch):
        query = urlencode({"state": "all", "head": f"{self.repo.split('/')[0]}:{branch}",
                           "per_page": 100})
        pages = self._api(f"repos/{self.repo}/pulls?{query}", pages=True)
        drafts = [self._draft(p) for page in pages for p in page]
        if len(drafts) > 1:
            raise StageBlocked("multiple PRs match the delivery branch", "DraftMismatch")
        return drafts[0] if drafts else None

    def _git_env(self):
        env = dict(self.env)
        auth = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {auth}", GIT_TERMINAL_PROMPT="0")
        return env

    def remote_head(self, branch):
        # matching-refs returns [] for an absent branch, without suppressing API errors.
        from urllib.parse import quote
        refs = self._api(f"repos/{self.repo}/git/matching-refs/{quote('heads/' + branch, safe='/')}")
        matches = [r["object"]["sha"] for r in refs if r["ref"] == f"refs/heads/{branch}"]
        return matches[0] if matches else None

    def publish(self, issue, base, branch, sha, body):
        existing = self.find_draft(branch)
        if existing:
            validate_draft(existing, self.repo, base, branch, issue)
            if existing.sha != sha:
                raise StageBlocked("draft head changed before update", "HeadMismatch")
            data = self._api(f"repos/{self.repo}/pulls/{existing.number}", "PATCH", {"body": body})
        else:
            data = self._api(f"repos/{self.repo}/pulls", "POST", {
                "title": issue.title, "body": body, "head": branch, "base": base, "draft": True,
            })
        draft = self._draft(data)
        validate_draft(draft, self.repo, base, branch, issue)
        if draft.sha != sha:
            raise StageBlocked("published draft head differs from reviewed SHA", "HeadMismatch")
        return draft
