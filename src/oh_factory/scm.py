"""Provider-neutral delivery contracts and trusted Git operations."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlsplit

from .errors import StageBlocked
from .environment import git_environment
from . import job_log
from ._vendor import github_client
from .feedback import DIAGNOSTIC_LIMIT, FeedbackSnapshot, Finding, bot_matches, diagnostic_text
from ._vendor.feedback_checks import DeliveryWatchdog, ReviewChecks

LOG_TIMEOUT = 120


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
            or not draft.draft or not draft.open or draft.merged):
        raise StageBlocked("existing draft does not match this open draft delivery", "DraftMismatch")


def require_draft_number(number):
    if type(number) is not int or number < 1:
        raise StageBlocked("recorded draft number is missing or invalid; reconcile it explicitly", "DraftMismatch")
    return number


def validate_recorded_draft(draft, number, repo, base, branch, issue, sha=None):
    """Accept only the recorded draft: a missing or replacement draft is never adopted."""
    require_draft_number(number)
    if not draft:
        raise StageBlocked("recorded draft is missing", "DraftMismatch")
    if type(draft.number) is not int or draft.number != number:
        raise StageBlocked("draft identity differs from the recorded draft", "DraftMismatch")
    validate_draft(draft, repo, base, branch, issue)
    if sha is not None and draft.sha != sha:
        raise StageBlocked("draft head differs from reviewed SHA", "HeadMismatch")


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
    def find_draft(self, branch: str, *, recorded: tuple[int, str, str, str, Issue] | None = None) -> Draft | None:
        """Pass validate_recorded_draft's (number, repo, base, branch, issue) to refuse any other draft."""
        ...
    def remote_head(self, branch: str) -> str | None: ...
    def push(self, workspace: Path, branch: str, sha: str, expected: str | None) -> None: ...
    def publish(self, issue: Issue, base: str, branch: str, sha: str, body: str,
                *, expected_number: int | None = None) -> Draft: ...
    def find_issue(self, marker: str) -> Issue | None: ...
    def create_issue(self, title: str, body: str) -> Issue: ...
    def feedback(self, draft: Draft, bots: dict[str, int]) -> FeedbackSnapshot: ...


class GitTimeout(subprocess.TimeoutExpired):
    """Git was killed, but filters or other helpers it started may still be writing."""

    code = "GitTimeout"

    def __init__(self, workspace, operation, timeout):
        # Arguments and output can include server-provided secrets; keep only the subcommand.
        super().__init__("git", timeout)
        self.workspace, self.operation = Path(workspace), operation

    def __str__(self):
        return f"git {self.operation} timed out after {self.timeout} seconds; its helpers may still be running"


def git(workspace: Path, *args: str, env=None, raw=False) -> str | bytes:
    try:
        result = subprocess.run(
            ["git", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null", *args],
            cwd=workspace, env=env, text=not raw, capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitTimeout(workspace, args[0], exc.timeout) from None
    if result.returncode:
        # Git errors can include server-provided secrets; keep them out of prompts/state.
        failure = StageBlocked(f"git {args[0]} failed (exit {result.returncode})", "GitFailed")
        failure.signaled = result.returncode < 0  # A killed Git may leave filters or other helpers writing.
        failure.workspace, failure.operation = Path(workspace), args[0]
        raise failure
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
        self.agent_env = {
            k: v for k, v in (self.env if agent_env is None else agent_env).items()
            if k not in (token_env, "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                         "GITHUB_ENTERPRISE_TOKEN", "GITLAB_TOKEN", "GL_TOKEN")
            and v != self.token
        }
        self.agent_env = git_environment(self.agent_env)
        self.remote = f"https://github.com/{repo}.git"

    def _api(self, path, method="GET", data=None, raw=False, issue_create=False):
        if issue_create:
            try:
                return github_client.github_request(self.token, method, "/" + path, body=data,
                                                    expected_status=201)[0]
            except HTTPError as error:
                status = error.code
                error.close()
                if status == 422:
                    raise StageBlocked("GitHub issue create rejected (HTTP 422)", "MirrorCreateRejected") from None
            except (OSError, HTTPException, ValueError, TypeError, RuntimeError):
                pass
            raise StageBlocked("GitHub issue create outcome is uncertain", "MirrorCreateUncertain") from None
        if raw:
            return self._job_log("/" + path)
        try:
            return github_client.github_request(self.token, method, "/" + path, body=data)[0]
        except (OSError, HTTPException, ValueError, TypeError, RuntimeError) as error:
            self._request_error(error, "pull request", method)

    def _job_log(self, path):
        """Download in an isolated child so one deadline covers DNS, redirects and the whole body."""
        # Trust only operator CA and proxy settings; never pass loader, Python or TLS key-log variables.
        env = {k: self.env[k] for k in job_log.ENV_NAMES if k in self.env and self.env[k] != self.token}
        boot = "import sys; sys.path.append(sys.argv[1]); from oh_factory.job_log import main; main(sys.argv[2])"
        command = [sys.executable, "-I", "-S", "-B", "-c", boot, str(Path(__file__).resolve().parents[1]), path]
        try:
            with tempfile.TemporaryFile() as output:
                result = subprocess.run(command, input=self.token.encode(), stdout=output,
                                        stderr=subprocess.DEVNULL, env=env, timeout=LOG_TIMEOUT)
                output.seek(0)
                record = output.read(job_log.RECORD_LIMIT + 1)
        except subprocess.TimeoutExpired:
            raise StageBlocked(f"GitHub job log download exceeded {LOG_TIMEOUT} seconds; retry later",
                               "SCMFailed") from None
        except (OSError, UnicodeError):
            result, record = None, b""
        if result and not record and result.returncode in job_log.FAILURES:
            raise StageBlocked(*job_log.FAILURES[result.returncode])
        # A truncated log always has a tail, so a lone "1" is a partial record.
        if (not result or result.returncode or record[:1] not in (b"0", b"1") or record == b"1"
                or len(record) > job_log.RECORD_LIMIT):
            raise StageBlocked("GitHub job log reader failed; check the Factory installation", "SCMFailed")
        return diagnostic_text(record[1:].decode("utf-8", errors="replace"), self.token,
                               truncated=record[:1] == b"1" or len(record) > DIAGNOSTIC_LIMIT + 1)

    @staticmethod
    def _malformed(resource):
        return StageBlocked(f"GitHub returned a malformed {resource} response", "SCMFailed")

    def _request_error(self, error, resource, method="GET"):
        code = "SCMFailed"
        if isinstance(error, HTTPError):
            status = error.code
            limited = job_log.rate_limited(error.headers)
            try:
                if status in (403, 429):
                    try:
                        limited |= bool(job_log.RATE_LIMIT.search(error.read(4096)))
                    except (OSError, HTTPException, ValueError):
                        pass
            finally:
                error.close()
            if status == 401:
                code, message = "SCMAuthRequired", f"GitHub {method} failed (HTTP 401); check publisher token"
            elif status == 429 or status == 403 and limited:
                message = f"GitHub {method} rate limited (HTTP {status}); retry later"
            elif status == 403:
                code, message = "SCMAuthRequired", f"GitHub {method} failed (HTTP 403); check token scope"
            else:
                message = f"GitHub {method} failed (HTTP {status})"
        elif isinstance(error, github_client.RedirectRefused):
            message = f"GitHub {method} redirect refused; request refused before forwarding"
        elif isinstance(error, HTTPException):
            message = "GitHub returned a malformed HTTP response; retry later"
        elif isinstance(error, (URLError, OSError)):
            message = "GitHub request could not run; check connectivity"
        elif isinstance(error, RuntimeError):
            message = "GitHub pagination exceeded 100 pages; retry later"
        else:
            message = f"GitHub returned a malformed {resource} response"
        raise StageBlocked(message, code) from None

    def _get(self, path, resource, params=None):
        try:
            return github_client.github_request(self.token, "GET", "/" + path, params=params)[0]
        except (OSError, HTTPException, ValueError, TypeError, RuntimeError) as error:
            self._request_error(error, resource)

    def _list(self, path, resource, params):
        try:
            return github_client.github_paginate(self.token, "/" + path, params)
        except (OSError, HTTPException, ValueError, TypeError, RuntimeError) as error:
            self._request_error(error, resource)

    def _wrapped_pages(self, path, resource, params, key):
        records, total = {}, None
        for page in range(1, 101):
            try:
                data, headers = github_client.github_request(
                    self.token, "GET", "/" + path, params={**params, "per_page": 100, "page": page})
            except (OSError, HTTPException, ValueError, TypeError, RuntimeError) as error:
                self._request_error(error, resource)
            if (not isinstance(data, dict) or not isinstance(data.get(key), list)
                    or type(data.get("total_count")) is not int or data["total_count"] < 0):
                raise self._malformed(resource)
            if total is not None and total != data["total_count"]:
                raise StageBlocked(f"GitHub returned an incomplete {key} inventory; retry later", "SCMFailed")
            total = data["total_count"]
            batch = data[key]
            for record in batch:
                if not isinstance(record, dict) or type(record.get("id")) is not int:
                    raise self._malformed(resource)
                self._feedback_record(record, key)
                if record["id"] in records and records[record["id"]] != record:
                    raise StageBlocked(f"GitHub returned a conflicting {key} inventory; retry later", "SCMFailed")
                records[record["id"]] = record
            if (github_client._has_next(headers)
                    or batch and (len(batch) >= 100 or len(records) < total)):
                continue
            if len(records) != total:
                raise StageBlocked(f"GitHub returned an incomplete {key} inventory; retry later", "SCMFailed")
            return list(records.values())
        raise StageBlocked("GitHub pagination exceeded 100 pages; retry later", "SCMFailed")

    def _fields(self, data, resource, *, required=(), optional=()):
        if not isinstance(data, dict):
            raise self._malformed(resource)
        for key, kind in required:
            if key not in data or type(data[key]) is not kind:
                raise self._malformed(resource)
        for key, kind in optional:
            if data.get(key) is not None and type(data[key]) is not kind:
                raise self._malformed(resource)

    def _read_issue(self, data, resource):
        self._fields(data, resource, required=(("number", int), ("title", str), ("html_url", str),
                     ("state", str), ("labels", list)), optional=(("body", str),))
        for label in data["labels"]:
            self._fields(label, resource, required=(("name", str),))
        if "body" not in data:
            raise self._malformed(resource)
        return self._issue(data)

    def _read_draft(self, data, resource):
        self._fields(data, resource, required=(("number", int), ("html_url", str), ("state", str),
                     ("draft", bool), ("base", dict), ("head", dict)),
                     optional=(("body", str), ("merged_at", str)))
        self._fields(data["base"], resource, required=(("ref", str), ("repo", dict)))
        self._fields(data["base"]["repo"], resource, required=(("full_name", str),))
        self._fields(data["head"], resource, required=(("ref", str), ("sha", str)), optional=(("repo", dict),))
        if data["head"].get("repo") is not None:
            self._fields(data["head"]["repo"], resource, required=(("full_name", str),))
        if (data["number"] < 1 or not data["html_url"].strip() or "body" not in data
                or "repo" not in data["head"]
                or ("merged" in data and type(data["merged"]) is not bool)):
            raise self._malformed(resource)
        expected = f"https://github.com/{self.repo}/pull/{data['number']}"
        if not data["html_url"].isascii() or data["html_url"].casefold() != expected.casefold():
            raise StageBlocked("GitHub returned a link to a different pull request", "DraftMismatch")
        return self._draft(data)

    def _feedback_record(self, record, resource):
        self._fields(record, resource, required=(("id", int),))
        if record["id"] <= 0:
            raise self._malformed(resource)
        if resource in ("reviews", "comments"):
            self._fields(record, resource, optional=tuple((k, str) for k in
                         ("body", "commit_id", "original_commit_id", "state")) + (("user", dict),))
            if record.get("user") is not None:
                self._fields(record["user"], resource, optional=(("login", str), ("id", int), ("type", str)))
        elif resource == "check_runs":
            self._fields(record, resource, required=(("head_sha", str), ("name", str), ("app", dict)),
                         optional=tuple((k, str) for k in ("status", "conclusion", "started_at", "html_url"))
                         + (("check_suite", dict),))
            self._fields(record["app"], resource, required=(("slug", str), ("id", int)), optional=(("name", str),))
            if (not record["name"].strip() or not record["app"]["slug"].strip()
                    or record["app"]["slug"] != record["app"]["slug"].strip() or record["app"]["id"] <= 0):
                raise self._malformed(resource)
            if record.get("check_suite") is not None:
                self._fields(record["check_suite"], resource, optional=(("id", int),))
                if record["check_suite"].get("id") is not None and record["check_suite"]["id"] <= 0:
                    raise self._malformed(resource)
        elif resource == "workflow_runs":
            self._fields(record, resource, required=(("run_number", int), ("workflow_id", int), ("head_sha", str), ("event", str)),
                         optional=tuple((k, str) for k in ("head_branch", "status", "conclusion", "name",
                                                          "html_url", "run_started_at", "created_at"))
                         + (("run_attempt", int), ("check_suite_id", int), ("repository", dict), ("head_repository", dict)))
            if (any(k not in record for k in ("head_branch", "status", "conclusion"))
                    or record["run_number"] <= 0 or record["workflow_id"] <= 0 or not record["event"].strip()
                    or record.get("head_branch") is not None and not record["head_branch"].strip()):
                raise self._malformed(resource)
            for key in ("repository", "head_repository"):
                if record.get(key) is not None:
                    self._fields(record[key], resource, optional=(("full_name", str),))
        elif resource == "jobs":
            self._fields(record, resource, optional=(("run_id", int), ("run_attempt", int))
                         + tuple((k, str) for k in ("head_sha", "status", "conclusion", "name", "html_url")))
        identity_keys = {"workflow_runs": ("run_attempt", "check_suite_id"), "jobs": ("run_attempt", "run_id")}
        for key in identity_keys.get(resource, ()):
            if record.get(key) is not None and record[key] <= 0:
                raise self._malformed(resource)
        if (resource in ("check_runs", "workflow_runs", "jobs") and record.get("head_sha") is not None
                and not re.fullmatch(r"[0-9a-f]{40}", record["head_sha"])):
            raise self._malformed(resource)

    def _workflow_diagnostics(self, run, draft):
        attempt = run.get("run_attempt", 1)
        jobs = self._wrapped_pages(f"repos/{self.repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs",
                                   "jobs", {"per_page": 100}, "jobs")
        failed = sorted((j for j in jobs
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
        records = self._list(f"repos/{self.repo}/issues", "issues",
                             {"state": "open", "labels": label, "per_page": 100})
        return self._read_issues(records)

    def _read_issues(self, records):
        if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
            raise self._malformed("issues")
        return [self._read_issue(r, "issues") for r in records if "pull_request" not in r]

    def get_issue(self, number):
        data = self._get(f"repos/{self.repo}/issues/{number}", "issue")
        if not isinstance(data, dict):
            raise self._malformed("issue")
        if "pull_request" in data:
            raise StageBlocked("source must be an issue", "IneligibleIssue")
        return self._read_issue(data, "issue")

    def completed_dependency(self, number):
        try:
            data = self._get(f"repos/{self.repo}/issues/{number}", "issue")
        except (StageBlocked, ValueError, TypeError):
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
        records = self._list(f"repos/{self.repo}/issues", "issues", {"state": "all", "per_page": 100})
        matches = [issue for issue in self._read_issues(records) if marker in issue.body]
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
                     p["body"] or "", p["draft"], p["state"] == "open",
                     p.get("merged") is True or bool(p.get("merged_at")))

    def find_draft(self, branch, *, recorded=None):
        records = self._list(f"repos/{self.repo}/pulls", "pulls",
                             {"state": "all", "head": f"{self.repo.split('/')[0]}:{branch}", "per_page": 100})
        drafts = [self._read_draft(p, "pulls") for p in records]
        if len(drafts) > 1:
            raise StageBlocked("multiple PRs match the delivery branch", "DraftMismatch")
        draft = drafts[0] if drafts else None
        if recorded is not None:
            validate_recorded_draft(draft, *recorded)
        return draft

    def _git_env(self):
        env = dict(self.agent_env)
        auth = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {auth}",
                   GIT_CONFIG_KEY_1="http.followRedirects", GIT_CONFIG_VALUE_1="false",
                   GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https")
        return env

    def remote_head(self, branch):
        # matching-refs returns [] for an absent branch, without suppressing API errors.
        from urllib.parse import quote
        refs = self._get(f"repos/{self.repo}/git/matching-refs/{quote('heads/' + branch, safe='/')}", "refs")
        if not isinstance(refs, list):
            raise self._malformed("refs")
        for ref in refs:
            self._fields(ref, "refs", required=(("ref", str), ("object", dict)))
            self._fields(ref["object"], "refs", required=(("sha", str),))
        matches = [r["object"]["sha"] for r in refs if r["ref"] == f"refs/heads/{branch}"]
        return matches[0] if matches else None

    def feedback(self, draft, bots):
        """Read provider records, never infer identity or commit from comment text."""
        try:
            prefix = f"repos/{self.repo}"
            findings = []
            if bots:
                for resource in ("reviews", "comments"):
                    records = self._list(f"{prefix}/pulls/{draft.number}/{resource}", resource, {"per_page": 100})
                    for record in records:
                        self._feedback_record(record, resource)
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

            # Feed one validated inventory to both the pinned watchdog and selector.
            workflows = self._wrapped_pages(f"{prefix}/actions/runs", "workflow_runs",
                                             {"head_sha": draft.sha}, "workflow_runs")
            def gh(method, path):
                parsed = urlsplit(path)
                pairs = parse_qsl(parsed.query, keep_blank_values=True)
                params = dict(pairs)
                page = int(params.get("page", "0"))
                if (method != "GET" or parsed.path != "/actions/runs" or len(params) != len(pairs)
                        or not 1 <= page <= 10 or params != {
                            "head_sha": draft.sha, "per_page": "100", "page": str(page)}):
                    raise self._malformed("workflow_runs")
                return {"workflow_runs": workflows[(page - 1) * 100:page * 100], "total_count": len(workflows)}
            watchdog = DeliveryWatchdog()
            watchdog.gh, watchdog.config = gh, {}
            passed = watchdog.ci_passed(draft.sha)
            checks = self._wrapped_pages(f"{prefix}/commits/{draft.sha}/check-runs", "check_runs",
                                         {"per_page": 100, "filter": "all"}, "check_runs")
            selector = ReviewChecks()
            current_checks = selector._latest_by_group(checks, draft.sha, selector._check_run_order,
                                                       lambda run: (run["name"], run["app"]["id"]))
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
                    if ((run.get("repository") or {}).get("full_name") != self.repo
                            or (run.get("head_repository") or {}).get("full_name") != self.repo
                            or run.get("head_branch") != draft.branch):
                        continue
                    actor, actor_id = "github-actions", run.get("workflow_id", 0)
                    source = "github-workflow"
                body = {k: run.get(k) for k in ("name", "conclusion", "html_url", "run_attempt")}
                if is_check:
                    annotations = self._get(f"{prefix}/check-runs/{run['id']}/annotations", "annotations", {"per_page": 100})
                    if not isinstance(annotations, list) or any(not isinstance(a, dict) for a in annotations):
                        raise self._malformed("annotations")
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
        except StageBlocked:
            raise
        except (AttributeError, TypeError, KeyError, ValueError):
            raise self._malformed("feedback") from None

    def publish_status(self, sha, context, state, description):
        if (not re.fullmatch(r"[0-9a-f]{40}", sha)
                or context not in {"software-factory/tests", "software-factory/review"}
                or state not in {"success", "pending"}
                or not re.fullmatch(r"Factory evidence [0-9a-f]{64}", description)):
            raise StageBlocked("invalid watchdog status input", "WatchdogStatusFailed")
        try:
            data = github_client.github_request(self.token, "POST", f"/repos/{self.repo}/statuses/{sha}",
                body={"context": context, "state": state, "description": description}, expected_status=201)[0]
            if (not isinstance(data, dict) or type(data.get("id")) is not int or data["id"] <= 0
                    or data.get("context") != context or data.get("state") != state
                    or data.get("description") != description):
                raise ValueError("invalid status response")
        except (OSError, HTTPException, ValueError, TypeError, RuntimeError) as error:
            if isinstance(error, HTTPError):
                error.close()
            raise StageBlocked("GitHub status write is unconfirmed; check Commit statuses write permission "
                               "and retry the handoff", "WatchdogStatusFailed") from None
        return data["id"]

    def publish(self, issue, base, branch, sha, body, *, expected_number=None):
        if expected_number is not None:
            require_draft_number(expected_number)
        existing = self.find_draft(branch)
        if expected_number is not None:
            identity = expected_number, self.repo, base, branch, issue, sha
            validate_recorded_draft(existing, *identity)
            # The branch inventory rules out ambiguity; the numbered PR is the last read before the write.
            existing = self._read_draft(self._api(f"repos/{self.repo}/pulls/{expected_number}"), "pull request")
            validate_recorded_draft(existing, *identity)
        if existing:
            validate_draft(existing, self.repo, base, branch, issue)
            if existing.sha != sha:
                raise StageBlocked("draft head changed before update", "HeadMismatch")
            data = self._api(f"repos/{self.repo}/pulls/{existing.number}", "PATCH", {"body": body})
        else:
            data = self._api(f"repos/{self.repo}/pulls", "POST", {
                "title": issue.title, "body": body, "head": branch, "base": base, "draft": True,
            })
        draft = self._read_draft(data, "pull request")
        validate_recorded_draft(draft, existing.number if existing else draft.number,
                                self.repo, base, branch, issue, sha)
        if existing and draft.body != body:
            raise StageBlocked("draft update did not confirm the requested body; retry submit", "DraftMismatch")
        return draft
