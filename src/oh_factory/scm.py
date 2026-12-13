"""Provider-neutral delivery contracts and trusted Git operations."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode, urlsplit

from .errors import StageBlocked
from .feedback import DIAGNOSTIC_LIMIT, FeedbackSnapshot, Finding, bot_matches, diagnostic_text
from ._vendor.feedback_checks import DeliveryWatchdog, ReviewChecks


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
    def checkout(self, workspace: Path, base: str, branch: str) -> dict | None: ...
    def find_draft(self, branch: str) -> Draft | None: ...
    def remote_head(self, branch: str) -> str | None: ...
    def push(self, workspace: Path, branch: str, sha: str, expected: str | None) -> None: ...
    def publish(self, issue: Issue, base: str, branch: str, sha: str, body: str) -> Draft: ...
    def find_issue(self, marker: str) -> Issue | None: ...
    def create_issue(self, title: str, body: str) -> Issue: ...
    def feedback(self, draft: Draft, bots: dict[str, int]) -> FeedbackSnapshot: ...


def git(workspace: Path, *args: str, env=None, raw=False) -> str | bytes:
    result = subprocess.run(
        ["git", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null", *args],
        cwd=workspace, env=env, text=not raw, capture_output=True, timeout=120,
    )
    if result.returncode:
        # Git errors can include server-provided secrets; keep them out of prompts/state.
        raise StageBlocked(f"git {args[0]} failed (exit {result.returncode})", "GitFailed")
    return result.stdout if raw or "-z" in args else result.stdout.strip()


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
            self._push(trusted, "push", f"--force-with-lease=refs/heads/{branch}:{expected or ''}",
                       remote, f"{sha}:refs/heads/{branch}", env=self._git_env())

    def _push(self, workspace, *args, env):
        try:
            result = subprocess.run(["git", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null", *args],
                                    cwd=workspace, env=env, text=True, capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            raise StageBlocked("git push could not run", "GitFailed") from None
        if result.returncode:
            denied = re.search(r"(?:HTTP[ /]|error:\s*)(?:401|403)\b|Authentication failed|could not read Username",
                               result.stderr or "", re.IGNORECASE)
            raise StageBlocked("authenticated git push failed", "SCMAuthRequired" if denied else "GitFailed")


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

    def _api(self, path, method="GET", data=None, pages=False, raw=False, issue_create=False):
        command = ["gh", "api", "--hostname", "github.com", path, "--method", method]
        if issue_create:
            command.append("--include")
        if pages:
            command += ["--paginate", "--slurp"]
        if data is not None:
            command += ["--input", "-"]
        try:
            # Raw job logs may be large; spool gh output instead of retaining it in memory.
            with tempfile.TemporaryFile() as output:
                result = subprocess.run(command, input=json.dumps(data) if data is not None else None,
                                        text=True, stdout=output if raw else subprocess.PIPE,
                                        stderr=subprocess.PIPE, env=self.env, timeout=120)
                if raw and result.returncode == 0:
                    size = output.tell()
                    output.seek(max(0, size - DIAGNOSTIC_LIMIT - 1))
                    return diagnostic_text(output.read().decode("utf-8", errors="replace"), self.token,
                                           truncated=size > DIAGNOSTIC_LIMIT)
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            if issue_create:
                raise StageBlocked("GitHub issue create outcome is uncertain", "MirrorCreateUncertain") from None
            raise StageBlocked("GitHub request could not run; check gh and connectivity", "SCMFailed") from None
        if issue_create:
            output = result.stdout.replace("\r\n", "\n")
            # gh may print multiple HTTP header blocks before the response body.
            statuses = []
            while output.startswith("HTTP/"):
                header, separator, output = output.partition("\n\n")
                status = re.fullmatch(r"HTTP/[0-9.]+ ([0-9]{3})(?: [^\n]*)?", header.split("\n", 1)[0])
                if not status or not separator:
                    statuses.clear()
                    break
                statuses.append(int(status[1]))
            if statuses and statuses[-1] == 422:
                raise StageBlocked("GitHub issue create rejected (HTTP 422)", "MirrorCreateRejected")
            if statuses and statuses[-1] == 201 and not result.returncode:
                try:
                    return json.loads(output)
                except ValueError:
                    pass
            raise StageBlocked("GitHub issue create outcome is uncertain", "MirrorCreateUncertain")
        if result.returncode:
            stderr = result.stderr or ""
            status = re.search(r"\(HTTP (401|403)\)", stderr)
            denied = (result.returncode == 4 or status and (status[1] == "401"
                      or not re.search(r"rate[ -]?limit", stderr, re.IGNORECASE)))
            raise StageBlocked(f"GitHub {method} failed (exit {result.returncode})",
                               "SCMAuthRequired" if denied else "SCMFailed")
        return json.loads(result.stdout)

    def _workflow_diagnostics(self, run, draft):
        attempt = run.get("run_attempt", 1)
        pages = self._api(f"repos/{self.repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100",
                          pages=True)
        failed = sorted((j for page in pages for j in page["jobs"]
                         if j.get("run_id") == run["id"] and j.get("head_sha") == draft.sha
                         and j.get("run_attempt") == attempt and j.get("status") == "completed"
                         and j.get("conclusion") in ("failure", "timed_out", "startup_failure")),
                        key=lambda j: j["id"])
        diagnostics = []
        for job in failed[:10]:
            details = {k: job.get(k) for k in ("id", "name", "conclusion", "html_url")}
            details["log"] = self._api(f"repos/{self.repo}/actions/jobs/{job['id']}/logs", raw=True)
            diagnostics.append(details)
        return {"jobs": diagnostics, "jobs_truncated": len(failed) > 10}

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

    def completed_dependency(self, number):
        try:
            data = self._api(f"repos/{self.repo}/issues/{number}")
        except (StageBlocked, ValueError):
            raise StageBlocked(f"cannot verify GitHub prerequisite #{number}; check repository access "
                               "and connectivity, then retry", "DependencyUnavailable") from None
        expected = f"https://github.com/{self.repo}/issues/{number}"
        if (not isinstance(data, dict) or type(data.get("number")) is not int
                or data["number"] != number or "pull_request" in data
                or not isinstance(data.get("html_url"), str)
                or data["html_url"].casefold() != expected.casefold()
                or data.get("state") not in ("open", "closed")):
            raise StageBlocked(f"GitHub prerequisite #{number} did not return the expected issue; "
                               "check the reference and repository", "DependencyUnavailable")
        return data["state"] == "closed" and data.get("state_reason") == "completed"

    def find_issue(self, marker):
        pages = self._api(f"repos/{self.repo}/issues?state=all&per_page=100", pages=True)
        matches = [self._issue(i) for page in pages for i in page
                   if "pull_request" not in i and marker in (i["body"] or "")]
        if len(matches) > 1:
            raise StageBlocked("multiple issues match the feature task marker", "FeatureConflict")
        return matches[0] if matches else None

    def create_issue(self, title, body):
        # Created children are deliberately unlabeled until a maintainer admits them.
        try:
            data = self._api(f"repos/{self.repo}/issues", "POST", {"title": title, "body": body},
                             issue_create=True)
            issue = self._issue(data)
            url = urlsplit(issue.url)
            if (type(issue.number) is not int or issue.number < 1 or url.netloc != "github.com"
                    or url.scheme != "https" or url.path.lower() != f"/{self.repo}/issues/{issue.number}".lower()
                    or url.query or url.fragment or "pull_request" in data or not issue.open or issue.labels
                    or issue.title != title or issue.body != body):
                raise ValueError
        except (ValueError, KeyError, AttributeError, TypeError):
            raise StageBlocked("GitHub returned an invalid issue create response", "MirrorCreateUncertain") from None
        return issue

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

    def feedback(self, draft, bots):
        """Read provider records, never infer identity or commit from comment text."""
        prefix = f"repos/{self.repo}"
        findings = []
        if bots:
            for resource in ("reviews", "comments"):
                pages = self._api(f"{prefix}/pulls/{draft.number}/{resource}?per_page=100", pages=True)
                records = [r for page in pages for r in page]
                if resource == "reviews":
                    latest = {}
                    for record in sorted(records, key=lambda r: r["id"]):
                        if record.get("commit_id") == draft.sha:
                            latest[(record.get("user") or {}).get("id")] = record
                    records = list(latest.values())
                for record in records:
                    actor = record.get("user") or {}
                    if (not bot_matches(actor, bots) or record.get("commit_id") != draft.sha
                            or record.get("state", "COMMENTED") not in ("COMMENTED", "CHANGES_REQUESTED")
                            or record.get("original_commit_id", draft.sha) != draft.sha):
                        continue
                    findings.append(Finding(self.repo, draft.number, draft.sha, "pr-agent",
                        f"{resource}:{record['id']}", record.get("body") or "", actor["login"], actor["id"], True))

        # Inject the existing transport into the pinned watchdog's read-only CI gate.
        workflows = []
        def gh(method, path):
            result = self._api(prefix + path)
            workflows.extend(result["workflow_runs"])
            return result
        watchdog = DeliveryWatchdog()
        watchdog.gh, watchdog.config = gh, {}
        passed = watchdog.ci_passed(draft.sha)
        pages = self._api(f"{prefix}/commits/{draft.sha}/check-runs?per_page=100&filter=all", pages=True)
        checks = [r for page in pages for r in page["check_runs"]]
        selector = ReviewChecks()
        current_checks = selector._latest_check_runs(draft.sha, checks)
        # Watchdog groups triggers independently: a green push cannot hide a red PR run.
        current_workflows = selector._latest_by_group(workflows, draft.sha,
            selector._workflow_run_order,
            lambda run: (run.get("workflow_id"), run.get("event"), run.get("head_branch")))
        known_suites = {r.get("check_suite_id") for r in workflows if r.get("head_sha") == draft.sha}
        completed_suites = {r.get("check_suite_id") for r in current_workflows if r.get("status") == "completed"}
        stale_suites = (known_suites - completed_suites) - {None}
        # A queued workflow rerun may not have created replacement check runs yet.
        current_checks = [r for r in current_checks
                          if (r.get("check_suite") or {}).get("id") not in stale_suites]
        reporters = current_checks + current_workflows
        classification, _ = selector._classify_runs(reporters)
        for run in reporters:
            if run.get("status") != "completed" or run.get("conclusion") not in (
                    "failure", "timed_out", "startup_failure"):
                continue
            is_check = "app" in run
            if is_check:
                app = run.get("app") or {}
                if not app.get("id"):
                    continue
                actor, actor_id = app.get("slug") or "check-app", app["id"]
                source = "github-check"
            else:
                if (run.get("repository", {}).get("full_name") != self.repo
                        or run.get("head_repository", {}).get("full_name") != self.repo
                        or run.get("head_branch") != draft.branch):
                    continue
                actor, actor_id = "github-actions", run.get("workflow_id", 0)
                source = "github-workflow"
            body = {k: run.get(k) for k in ("name", "conclusion", "html_url", "run_attempt")}
            if is_check:
                annotations = self._api(f"{prefix}/check-runs/{run['id']}/annotations?per_page=100")
                body.update(output=diagnostic_text(json.dumps(run.get("output"), sort_keys=True), self.token),
                            annotations=diagnostic_text(json.dumps(annotations, sort_keys=True), self.token),
                            annotations_truncated=len(annotations) == 100)
            else:
                body.update(self._workflow_diagnostics(run, draft))
            findings.append(Finding(self.repo, draft.number, draft.sha, source,
                f"{run['id']}:{run.get('run_attempt', 1)}", json.dumps(body, sort_keys=True).replace(self.token, "[REDACTED]"),
                actor, actor_id, True))
        ci = ("passed" if passed and reporters and classification == "green" else
              "failed" if classification == "blocked" else "pending")
        return FeedbackSnapshot(draft.sha, tuple(findings), ci)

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
