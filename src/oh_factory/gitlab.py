"""GitLab mapping for the existing delivery gate and read-only tracker hierarchy."""

from __future__ import annotations

import base64
import json
import os
import re
import time
from datetime import date, datetime, timezone
from email.parser import HeaderParser
from http.client import HTTPException, HTTPSConnection
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPSHandler

from ._vendor.gitlab import GitLab as Transport, _request, origin
from .errors import StageBlocked
from .environment import git_environment
from .config import validate_gitlab_api_url
from .scm import (Draft, GitRemote, Issue, WorkItem, git, require_draft_number, validate_draft,
                  validate_recorded_draft)
from .feedback import DIAGNOSTIC_LIMIT, FeedbackSnapshot, Finding, bot_matches, diagnostic_text, redact
from .job_log import _Response
from .redaction import JSON_STRING


_FIELDS = """id iid title description webUrl state workItemType { name }
namespace { fullPath } project { fullPath }"""


class _HeaderBlocks:
    """Check each header block, including a 100's, before http.client discards or urllib acts on it."""

    def __init__(self, fp):
        self.fp, self.block = fp, None           # None: the next line is a status line

    def readline(self, limit=-1):
        line = self.fp.readline(limit)
        if self.block is None:
            self.block = []
            return line
        self.block.append(line)
        if line == b"\r\n":
            parsed = HeaderParser().parsestr(b"".join(self.block).decode("iso-8859-1"))
            if parsed.defects or parsed.get_unixfrom() or parsed.get_payload():
                raise HTTPException("malformed response header block")
            self.block = None
        return line

    def close(self):
        self.fp.close()


class _TraceResponse(_Response):
    def begin(self):
        fp = self.fp
        self.fp = _HeaderBlocks(fp)              # the shared line guard wraps this one
        try:
            super().begin()
        finally:
            self.fp = None if fp.closed else fp   # http.client closes it on a bad status line


class _TraceConnection(HTTPSConnection):
    response_class = _TraceResponse


class _TraceHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_TraceConnection, req, context=self._context)


_SIZE_LINE = re.compile(rb"([0-9A-Fa-f]+)(?:[ \t]*;[^\r\n]*)?\r\n")
# One field per line or the final blank line; folded trailers are refused.
_TRAILER_LINE = re.compile(rb"(?:[!#$%&'*+.^_`|~0-9A-Za-z-]+:[^\x00-\x08\x0a-\x1f\x7f]*)?\r\n")


class _ChunkGuard:
    """Check framing http.client discards. Relies on CPython's private fp and chunk_left."""

    def __init__(self, response):
        self.response, self.fp = response, response.fp
        self.trailers = self.complete = False

    def read(self, size=-1):
        left = self.response.chunk_left          # 0: the next two bytes end a chunk
        if not 0 < size <= min(8192, left or 2):
            raise HTTPException("invalid chunk read")       # nothing has been read
        data = self.fp.read(size)
        if not left and data != b"\r\n":
            raise HTTPException("invalid chunk delimiter")
        return data

    def readline(self, limit=-1):
        if not 0 < limit <= 65537:               # http.client's own line limit, plus one
            raise HTTPException("unbounded chunk line")
        line = self.fp.readline(limit)
        valid = (_TRAILER_LINE if self.trailers else _SIZE_LINE).fullmatch(line)
        if not valid:
            raise HTTPException("invalid chunk line")
        if self.trailers:
            self.complete = line == b"\r\n"
        else:
            self.trailers = not valid[1].strip(b"0")
        return line

    def flush(self):
        self.fp.flush()

    def close(self):
        self.fp.close()


def _read_trace(response, token):
    """Return the redacted tail of a complete trace."""
    headers = response.headers
    lengths = [v.strip(" \t") for v in headers.get_all("Content-Length", [])]
    codings = [v.strip(" \t").lower() for v in headers.get_all("Transfer-Encoding", [])]
    if (response.status != 200 or headers.defects or headers.get_unixfrom() or headers.get_payload()
            or headers.get_all("Content-Range")
            or any(v.strip(" \t").lower() != "identity" for v in headers.get_all("Content-Encoding", []))
            or len(lengths) + len(codings) > 1 or any(v != "chunked" for v in codings)
            or any(not re.fullmatch(r"[0-9]{1,18}", v) for v in lengths)
            # The parser must agree: "chunked " is otherwise left undecoded.
            or bool(response.chunked) != bool(codings)
            or response.length != (int(lengths[0]) if lengths else None)):
        raise ValueError("unsupported GitLab trace response")
    guard = None
    if codings:
        response.fp = guard = _ChunkGuard(response)
    size = 0

    def body():
        nonlocal size
        while chunk := response.read(8192):
            size += len(chunk)
            yield chunk
        if lengths and size != int(lengths[0]):
            raise ValueError("incomplete GitLab trace response")
        if guard and not (guard.complete and response.isclosed() and response.chunk_left is None):
            raise ValueError("incomplete GitLab trace response")

    tail = b""
    for output in redact(body(), {token.encode()}):
        tail = (tail + output)[-(DIAGNOSTIC_LIMIT + 1):]
    return diagnostic_text(tail.decode("utf-8", errors="replace"), None,
                           truncated=size > DIAGNOSTIC_LIMIT or len(tail) > DIAGNOSTIC_LIMIT)


def _redact_json(value, token):
    """Redact inside decoded JSON strings only, so every other value keeps its type."""
    def clean(match):
        return json.dumps(json.loads(match[0]).replace(token, "[REDACTED]"))
    return json.loads(JSON_STRING.sub(clean, json.dumps(value, sort_keys=True)))


class GitLab(GitRemote):
    def __init__(self, repo, token_env, api_url="https://gitlab.com/api/v4", env=None, agent_env=None):
        self.repo = repo
        try:
            self.api_url = validate_gitlab_api_url(api_url)
        except ValueError as exc:
            raise StageBlocked(str(exc), "SCMConfigInvalid") from None
        self.env = dict(os.environ if env is None else env)
        self.token = self.env.get(token_env)
        if not self.token:
            raise StageBlocked(f"set {token_env} to a GitLab token with api scope and Developer access",
                               "SCMAuthRequired")
        self.agent_env = {
            k: v for k, v in (self.env if agent_env is None else agent_env).items()
            if k not in (token_env, "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                         "GITHUB_ENTERPRISE_TOKEN", "GITLAB_TOKEN", "GL_TOKEN")
            and v != self.token
        }
        self.agent_env = git_environment(self.agent_env)
        self.transport = Transport(self.api_url, self.token)
        self._project_data = None

    def _call(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except HTTPError as exc:
            status = exc.code
            exc.close()
            if status in (401, 403):
                raise StageBlocked("GitLab access denied; check token expiry, api scope and project role",
                                   "SCMAuthRequired") from None
            raise StageBlocked(f"GitLab HTTP {status}; check instance URL, resource ID and permissions",
                               "SCMFailed") from None
        except (URLError, OSError, ValueError, TimeoutError):
            # Never persist server bodies, URLs, or transport exceptions containing credentials.
            raise StageBlocked("GitLab request failed; check connectivity, response and same-origin redirects",
                               "SCMFailed") from None

    def _api(self, path, method="GET", data=None, params=None, pages=False):
        if pages:
            return self._call(lambda: list(self.transport.pages(path, params)))
        return self._call(self.transport.request, method, path, params=params, body=data)

    def _path(self, suffix=""):
        return self.transport.path(str(self._project()["id"]), suffix).rstrip("/")

    def _job_trace(self, job_id):
        path = self._path(f"jobs/{job_id}/trace")

        def fetch():
            try:
                return self.transport.request("GET", path, read=lambda r: _read_trace(r, self.token),
                                              handlers=(_TraceHandler(),))
            except HTTPException:
                raise ValueError("invalid GitLab trace response") from None
        return self._call(fetch)

    def _project(self):
        if self._project_data is None:
            data = self._api(self.transport.path(self.repo, "").rstrip("/"))
            if (not isinstance(data, dict) or type(data.get("id")) is not int or data["id"] < 1
                    or (self.repo.isdecimal() and int(self.repo) != data["id"])):
                raise StageBlocked("GitLab project resolution did not confirm the requested identity",
                                   "SourceMismatch")
            self._project_data = data
        return self._project_data

    @property
    def canonical_repo(self):
        return f"{self.api_url}/projects/{self._project()['id']}"

    def require_safe_publication(self):
        message = ("GitLab branch publication requires a verified active project access token for "
                   "the bound project, with Maintainer access and api + write_repository scopes")
        token = self._api("/personal_access_tokens/self")
        if (not isinstance(token, dict) or type(token.get("id")) is not int or token["id"] < 1
                or type(token.get("user_id")) is not int or token["user_id"] < 1):
            raise StageBlocked(message, "GitLabPublicationUnverified")
        # GitLab resolves this token ID only among the numeric project's resource bots.
        project_token = self._api(self._path(f"access_tokens/{token['id']}"))
        if (not isinstance(project_token, dict) or project_token.get("id") != token["id"]
                or type(project_token.get("id")) is not int
                or project_token.get("user_id") != token["user_id"]
                or type(project_token.get("user_id")) is not int
                or type(project_token.get("access_level")) is not int
                or project_token["access_level"] not in (40, 50)):
            raise StageBlocked(message, "GitLabPublicationUnverified")
        for record in (token, project_token):
            scopes = record.get("scopes")
            expiry = record.get("expires_at")
            try:
                unexpired = ("expires_at" in record and (expiry is None or
                             date.fromisoformat(expiry) > datetime.now(timezone.utc).date()))
            except (ValueError, TypeError):
                unexpired = False
            if (record.get("active") is not True or record.get("revoked") is not False
                    or not unexpired or not isinstance(scopes, list)
                    or not all(isinstance(scope, str) for scope in scopes)
                    or not {"api", "write_repository"}.issubset(scopes)):
                raise StageBlocked(message, "GitLabPublicationUnverified")

    def push(self, workspace, branch, sha, expected):
        self.require_safe_publication()
        # Refresh a renamed URL by numeric identity; the token prevents writes after path reuse.
        self._refresh_project()
        super().push(workspace, branch, sha, expected)

    def _refresh_project(self):
        project = self._api(self._path())
        if not isinstance(project, dict):
            raise StageBlocked("GitLab project identity response is invalid", "SourceMismatch")
        self._require_owner(project, "id")
        self._project_data = project

    def checkout(self, workspace, base, branch):
        expected = self.remote_head(base)
        if not expected:
            raise StageBlocked("bound GitLab project's base branch was not found", "SourceMismatch")
        super().checkout(workspace, base, branch)
        if git(workspace, "rev-parse", "HEAD", env=self.agent_env) != expected:
            raise StageBlocked("fetched checkout differs from the bound GitLab project's base SHA",
                               "SourceMismatch")
        return {"destination": self.canonical_repo, "base": base, "sha": expected}

    def _require_owner(self, data, *fields):
        project_id = self._project()["id"]
        if any(type(data.get(field)) is not int or data[field] != project_id for field in fields):
            raise StageBlocked("GitLab response does not belong to the bound numeric project",
                               "SourceMismatch")

    @property
    def repo_aliases(self):
        data = self._project()
        return {self.repo, str(data['id']), data['path_with_namespace'], self.canonical_repo}

    def _on_instance(self, url):
        """Accept only a credential-free HTTPS URL on the configured instance origin."""
        try:
            parts = urlsplit(url)
            return (parts.scheme == "https" and origin(url) == origin(self.api_url)
                    and parts.username is None and parts.password is None
                    and not parts.query and not parts.fragment
                    and not any(c.isspace() or ord(c) < 32 for c in url))
        except (AttributeError, TypeError, ValueError):
            return False

    def _project_web_url(self):
        # Bind the browser address to the numeric project's current namespace, never an old configured alias.
        project = self._project()
        url, namespace = project.get("web_url"), project.get("path_with_namespace")
        if (not isinstance(namespace, str) or len(namespace.split("/")) < 2
                or any(part in ("", ".", "..") for part in namespace.split("/"))
                or any(c in "\\%?#" or c.isspace() or ord(c) < 32 for c in namespace)
                or not self._on_instance(url)
                or url != self.api_url.removesuffix("/api/v4") + "/" + quote(namespace, safe="/")):
            raise StageBlocked("GitLab project web URL does not match its canonical namespace and "
                               "configured instance prefix", "SourceMismatch")
        return url

    def _mr_url(self, number):
        return f"{self._project_web_url()}/-/merge_requests/{number}"

    @property
    def remote(self):
        url = self._project()["http_url_to_repo"]
        if not self._on_instance(url) or not urlsplit(url).path.endswith(".git"):
            raise StageBlocked("GitLab clone URL must be credential-free HTTPS on the configured instance origin",
                               "UnsafeCloneURL")
        return url

    def _git_env(self):
        env = dict(self.agent_env)
        auth = base64.b64encode(f"oauth2:{self.token}".encode()).decode()
        instance = urlsplit(self.api_url)
        scope = f"https://{instance.netloc}/"
        env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0=f"http.{scope}.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {auth}",
                   GIT_CONFIG_KEY_1="http.followRedirects", GIT_CONFIG_VALUE_1="false",
                   GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https")
        return env

    @staticmethod
    def _issue(data):
        return Issue(data["iid"], data["title"], data.get("description") or "", data["web_url"],
                     tuple(data.get("labels", [])), data["state"] == "opened")

    def eligible_issues(self, label):
        data = self._api(self._path("issues"), params={"state": "opened", "labels": label,
                         "scope": "all", "issue_type": "issue"}, pages=True)
        issues = []
        for item in data:
            self._require_owner(item, "project_id")
            if item.get("issue_type", "issue") == "issue":
                issues.append(self._issue(item))
        return issues

    def get_issue(self, number):
        data = self._api(self._path(f"issues/{number}"))
        self._require_owner(data, "project_id")
        if data.get("issue_type", "issue") != "issue":
            raise StageBlocked("single-issue delivery requires an issue; inspect other types through the tracker",
                               "IneligibleIssue")
        return self._issue(data)

    @staticmethod
    def _malformed_mr():
        return StageBlocked("GitLab returned a malformed merge request response", "SCMFailed")

    def _mr_number(self, data, expected=None):
        """Check an MR's wire identity before its number can select another resource."""
        number = data.get("iid") if isinstance(data, dict) else None
        if type(number) is not int or number < 1:
            raise self._malformed_mr()
        if expected is not None and number != expected:
            raise StageBlocked("GitLab returned a different merge request than requested", "DraftMismatch")
        return number

    def _draft(self, data):
        self._mr_number(data)
        self._require_owner(data, "source_project_id", "target_project_id")
        # work_in_progress is GitLab's deprecated alias of draft; when both are sent they must agree.
        flags = [data[key] for key in ("draft", "work_in_progress") if key in data]
        if (any(type(data.get(key)) is not str for key in
                ("web_url", "target_branch", "source_branch", "sha", "state"))
                or not flags or any(type(flag) is not bool for flag in flags) or flags[0] != flags[-1]
                or type(data.get("description")) not in (str, type(None))
                or not data["web_url"].strip()):
            raise self._malformed_mr()
        if data["web_url"] != self._mr_url(data["iid"]):
            raise StageBlocked("GitLab returned a link to a different merge request", "DraftMismatch")
        project_id = self._project()["id"]
        return Draft(data["iid"], data["web_url"],
                     self.repo if data["target_project_id"] == project_id else str(data["target_project_id"]),
                     self.repo if data["source_project_id"] == project_id else str(data["source_project_id"]),
                     data["target_branch"], data["source_branch"], data["sha"], data.get("description") or "",
                     flags[0], data["state"] == "opened",
                     data["state"] == "merged")

    def find_issue(self, marker):
        data = self._api(self._path("issues"), params={"scope": "all", "issue_type": "issue"}, pages=True)
        for item in data:
            self._require_owner(item, "project_id")
        matches = [self._issue(i) for i in data if i.get("issue_type", "issue") == "issue"
                   and marker in (i.get("description") or "")]
        if len(matches) > 1:
            raise StageBlocked("multiple issues match the factory marker", "FindingConflict")
        return matches[0] if matches else None

    def create_issue(self, title, body):
        data = self._api(self._path("issues"), "POST", {"title": title, "description": body})
        self._require_owner(data, "project_id")
        return self._issue(data)

    def _prepared_draft(self, data, expected=None, recorded=None):
        number = self._mr_number(data, expected)
        # GitLab can return a newly created MR before its head SHA is populated.
        for retries in range(3, -1, -1):
            self._mr_number(data, number)
            if data.get("sha") not in (None, ""):
                return self._draft(data)
            # Only the head may be pending: validate the rest before following this response.
            pending = self._draft({**data, "sha": ""})
            if recorded is not None:
                validate_recorded_draft(pending, *recorded)
            if retries:
                time.sleep(0.5)
                data = self._api(self._path(f"merge_requests/{number}"))
        raise StageBlocked("GitLab is still preparing the MR head; retry publication shortly",
                           "MRNotReady")

    def find_draft(self, branch, *, recorded=None):
        data = self._api(self._path("merge_requests"), params={"state": "all", "scope": "all",
                         "source_branch": branch}, pages=True)
        if len(data) > 1:
            raise StageBlocked("multiple MRs match the delivery branch", "DraftMismatch")
        if not data:
            return None
        number = self._mr_number(data[0], recorded[0] if recorded else None)
        if "web_url" in data[0] and data[0]["web_url"] != self._mr_url(number):
            # The project may have been renamed; refresh it here so the numbered MR stays the last read.
            self._refresh_project()
        # Fetch the full MR to obtain its authoritative current SHA/draft state.
        return self._prepared_draft(self._api(self._path(f"merge_requests/{number}")), number, recorded)

    def remote_head(self, branch):
        # A filtered list distinguishes an absent branch from an inaccessible project.
        data = self._api(self._path("repository/branches"), params={"search": branch}, pages=True)
        return next((b["commit"]["id"] for b in data if b["name"] == branch), None)

    def publish(self, issue, base, branch, sha, body, *, expected_number=None):
        if expected_number is not None:
            require_draft_number(expected_number)
        # An unchanged SHA skips push and its token check, so authorize metadata writes here too.
        # The lookup then ends with the numbered MR read, the last one before an update.
        self.require_safe_publication()
        if expected_number is None:
            existing = self.find_draft(branch)
        else:
            recorded = expected_number, self.repo, base, branch, issue
            existing = self.find_draft(branch, recorded=recorded)
            validate_recorded_draft(existing, *recorded, sha)
        if existing:
            validate_draft(existing, self.repo, base, branch, issue)
            if existing.sha != sha:
                raise StageBlocked("draft head changed before update", "HeadMismatch")
            data = self._api(self._path(f"merge_requests/{existing.number}"), "PUT", {"description": body})
            # The reply itself must confirm the update; a reread could mask a contradiction.
            self._mr_number(data, existing.number)
            draft = self._draft(data)
        else:
            self._project_web_url()
            data = self._api(self._path("merge_requests"), "POST", {
                "title": ("Draft: " + issue.title)[:255], "description": body,
                "source_branch": branch, "target_branch": base,
            })
            draft = self._prepared_draft(data)
        validate_recorded_draft(draft, existing.number if existing else draft.number,
                                self.repo, base, branch, issue, sha)
        if existing and draft.body != body:
            raise StageBlocked("draft update did not confirm the requested body; retry submit", "DraftMismatch")
        return draft

    def pipelines(self, number):
        """Read MR pipeline IDs, SHAs, statuses and URLs without interpreting merge readiness."""
        return self._api(self._path(f"merge_requests/{number}/pipelines"), pages=True)

    def feedback(self, draft, bots):
        findings = []
        users = {}
        if bots:
            for discussion in self.discussions(draft.number):
                if discussion.get("resolved"):
                    continue
                for note in discussion.get("notes", []):
                    actor = note.get("author") or {}
                    position = note.get("position") or {}
                    if (note.get("system") or note.get("resolved")
                            or position.get("head_sha") != draft.sha
                            or type(actor.get("id")) is not int
                            or bots.get(actor.get("username")) != actor.get("id")):
                        continue
                    uid = actor["id"]
                    if uid not in users:
                        users[uid] = self._api(f"/users/{uid}")
                    if not bot_matches(users[uid], bots, gitlab=True) or users[uid]["username"] != actor["username"]:
                        continue
                    findings.append(Finding(self.repo, draft.number, draft.sha, "pr-agent",
                        f"note:{note['id']}", note.get("body") or "", actor["username"], uid, True))
        # Latest pipeline per source/ref; a newer pending run supersedes an old failure.
        latest = {}
        project_id = self._project()["id"]
        for summary in sorted(self.pipelines(draft.number), key=lambda p: p["id"], reverse=True):
            if summary.get("sha") != draft.sha:
                continue
            pipeline = self._api(self._path(f"pipelines/{summary['id']}"))
            ref = pipeline.get("ref")
            owned_ref = (ref == draft.branch or (ref == f"refs/merge-requests/{draft.number}/head"
                         and pipeline.get("source") == "merge_request_event"))
            if (pipeline.get("sha") != draft.sha or not owned_ref
                    or pipeline.get("project_id") != project_id):
                continue
            latest.setdefault((pipeline.get("source"), pipeline["ref"]), pipeline)
        for pipeline in latest.values():
            if pipeline["status"] != "failed":
                continue
            jobs = self._api(self._path(f"pipelines/{pipeline['id']}/jobs"),
                             params={"include_retried": "false"}, pages=True)
            failed = [j for j in jobs if j.get("status") == "failed" and not j.get("allow_failure")
                      and (j.get("commit") or {}).get("id") == draft.sha]
            for job in failed:
                body = {k: _redact_json(job.get(k), self.token)
                        for k in ("name", "stage", "failure_reason", "web_url")}
                body["trace"] = self._job_trace(job["id"])
                findings.append(Finding(self.repo, draft.number, draft.sha, "gitlab-job",
                    str(job["id"]), json.dumps(body, sort_keys=True), "gitlab-ci", project_id, True))
            if not jobs:
                findings.append(Finding(self.repo, draft.number, draft.sha, "gitlab-pipeline",
                    str(pipeline["id"]), json.dumps({k: pipeline.get(k) for k in (
                        "status", "web_url", "yaml_errors")}, sort_keys=True), "gitlab-ci", project_id, True))
        ci = ("passed" if latest and all(p["status"] == "success" for p in latest.values()) else
              "failed" if any(p["status"] == "failed" for p in latest.values()) else "pending")
        return FeedbackSnapshot(draft.sha, tuple(findings), ci)

    def discussions(self, number, resource="merge_requests"):
        if resource not in ("issues", "merge_requests"):
            raise ValueError("discussions resource must be issues or merge_requests")
        return self._api(self._path(f"{resource}/{number}/discussions"), pages=True)

    def add_discussion(self, number, body, resource="merge_requests", discussion_id=None):
        if resource not in ("issues", "merge_requests"):
            raise ValueError("discussions resource must be issues or merge_requests")
        suffix = f"{resource}/{number}/discussions"
        if discussion_id is not None:
            suffix += f"/{quote(discussion_id, safe='')}/notes"
        return self._api(self._path(suffix), "POST", {"body": body})

    def _work_item(self, namespace, number, cursor=None, children=False):
        hierarchy = ("children(first: 100, after: $after) { nodes { " + _FIELDS + " } "
                     "pageInfo { hasNextPage endCursor } }") if children else "parent { id }"
        query = ("query($namespace: ID!, $iid: String!, $after: String) { "
                 "namespace(fullPath: $namespace) { workItem(iid: $iid) { " + _FIELDS +
                 " widgets { ... on WorkItemWidgetHierarchy { " + hierarchy + " } } } } }")
        # Unused variables are rejected by GraphQL validation.
        if not children:
            query = query.replace(", $after: String", "")
        variables = {"namespace": namespace, "iid": str(number)}
        if children:
            variables["after"] = cursor
        data = self._call(_request, self.api_url.removesuffix("/v4") + "/graphql", "POST",
                          {"query": query, "variables": variables}, self.transport.headers)
        if data.get("errors"):
            codes = {e.get("extensions", {}).get("code") for e in data["errors"]}
            if codes & {"undefinedField", "undefinedType", "argumentNotAccepted"}:
                raise StageBlocked("GitLab Work Item hierarchy schema is unavailable; upgrade the instance "
                                   "or enable Work Items for this namespace/tier", "UnsupportedWorkItems")
            raise StageBlocked("GitLab Work Item query failed; check namespace, IID, permissions and instance "
                               "Work Item support", "WorkItemQueryFailed")
        ns = (data.get("data") or {}).get("namespace")
        item = (ns or {}).get("workItem")
        if item is None:
            raise StageBlocked("Work Item not visible; check namespace path, namespace-local IID and token access",
                               "WorkItemNotFound")
        return item

    @staticmethod
    def _item(data):
        parent = next((w.get("parent") for w in data.get("widgets", []) if "parent" in w), None)
        return WorkItem(data["id"], int(data["iid"]), data["namespace"]["fullPath"],
                        (data.get("project") or {}).get("fullPath"), data["workItemType"]["name"],
                        data["title"], data.get("description") or "", data["webUrl"],
                        data["state"].lower() in ("opened", "open"), (parent or {}).get("id"))

    def get_work_item(self, namespace, number):
        return self._item(self._work_item(namespace, number))

    def children(self, namespace, number):
        result, cursor, seen = [], None, set()
        while True:
            data = self._work_item(namespace, number, cursor, children=True)
            connection = next((w["children"] for w in data["widgets"] if "children" in w), None)
            if connection is None:
                raise StageBlocked("Work Item has no accessible hierarchy widget; check its type, namespace "
                                   "feature flags, GitLab tier and permissions", "UnsupportedWorkItems")
            result.extend(self._item(i) for i in connection["nodes"])
            page = connection["pageInfo"]
            if not page["hasNextPage"]:
                return result
            cursor = page["endCursor"]
            if not cursor or cursor in seen:
                raise StageBlocked("GitLab hierarchy pagination did not advance; retry after checking instance support",
                                   "WorkItemQueryFailed")
            seen.add(cursor)
