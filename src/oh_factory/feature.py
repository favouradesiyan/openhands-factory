"""Durable feature graphs coordinating the existing issue-to-draft pipeline."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import re
import uuid
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .dependencies import dependency_numbers
from .delivery import Delivery, approved, issue_snapshot
from .errors import ConfigError, StageBlocked
from .lease import Lease
from .scm import merged_delivery


class ChildSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    repo: str
    issue: int | None = Field(default=None, ge=1)
    title: str = ""
    body: str = ""
    depends_on: list[str] = Field(default_factory=list)


class FeatureSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str
    parent: int | None = Field(default=None, ge=1)
    title: str = ""
    body: str = ""
    approved: bool = False
    tasks: list[ChildSpec] = Field(min_length=1)


def identity(project, number):
    return f"{project.scm}:{project.repo}#{number}"


def _run_child(config, db, project, number, env, executor_factory, scms, skip_preflight, reservation):
    # Spawn, rather than fork SDK threads/locks. Each process owns its SQLite
    # connection and ambient SDK environment for the entire conversation lifetime.
    from .coordinator import Coordinator
    from .state import StateStore
    store = StateStore(db)
    try:
        c = Coordinator(config, store, executor_factory, env, skip_preflight, scms)
        return Delivery(c, project).submit(number, reservation)
    finally:
        store.close()


class FeatureFactory:
    def __init__(self, coordinator):
        self.c, self.store = coordinator, coordinator.store

    def _project(self, name):
        p = self.c.config.projects.get(name)
        if p is None or not p.scm:
            raise StageBlocked(f"missing delivery project mapping: {name}", "RepoMappingMissing")
        return p

    def _mapped(self, repo, provider=None):
        matches = [(name, p) for name, p in self.c.config.projects.items()
                   if p.scm and (provider is None or p.scm == provider) and
                   (p.repo == repo or (p.scm == "gitlab"
                                      and repo in self.c.scm(name).repo_aliases))]
        if len(matches) != 1:
            raise StageBlocked(f"repository needs exactly one project mapping: {repo}", "RepoMappingMissing")
        return matches[0]

    def _reference(self, ref):
        match = re.fullmatch(r"([a-z]+):([^#]+)#([1-9][0-9]*)", ref)
        if not match:
            raise StageBlocked(f"unresolved or ambiguous dependency: {ref}", "AmbiguousDependency")
        provider, repo, number = match.groups()
        name, project = self._mapped(repo, provider)
        return name, project, int(number)

    def check_unregistered(self, project, number):
        """Old failed imports must not turn feature children into ordinary issues."""
        p = self._project(project)
        aliases = self.c.scm(project).repo_aliases if p.scm == "gitlab" else {p.repo}
        for graph in self.store.features():
            for task in graph["tasks"].values():
                if (task.get("issue") == number and not task.get("identity")
                        and task["repo"] in aliases):
                    raise StageBlocked("feature child awaits durable membership reconciliation",
                                       "FeatureReconciliationRequired")

    def _canonical_reference(self, ref):
        name, _, number = self._reference(ref)
        return self.c.issue_identity(name, number)

    def _validate(self, data):
        tasks = data["tasks"]
        self._project(data["spec"]["project"])
        for task in tasks.values():
            if task.get("identity"):
                name, p, _ = self._reference(task["identity"])
            else:
                name, p = self._mapped(task["repo"])
            if name != task["project"] or p.base_branch != task["base"]:
                raise StageBlocked("feature repository mapping or base changed", "SourceMismatch")
            for dep in task["deps"]:
                if dep not in tasks:
                    self._reference(dep)
        # Include persisted external edges so separately imported features cannot
        # hide a cycle behind repository-qualified references.
        graphs = {f["feature_id"]: f for f in self.store.features()}
        graphs[data["feature_id"]] = data
        edges = {}
        roots = []
        for fid, graph in graphs.items():
            nodes = {k: t.get("identity") or (fid, k) for k, t in graph["tasks"].items()}
            for key, task in graph["tasks"].items():
                node = nodes[key]
                edges[node] = []
                for dep in task["deps"]:
                    if dep in nodes:
                        edges[node].append(nodes[dep])
                    else:
                        try:
                            edges[node].append(self._canonical_reference(dep))
                        except StageBlocked:
                            if fid == data["feature_id"]:
                                raise
                            edges[node].append(dep)
                if fid == data["feature_id"]:
                    roots.append(node)
        visiting, visited = set(), set()
        def visit(node):
            if node in visiting:
                raise StageBlocked("feature dependency graph contains a cycle", "DependencyCycle")
            if node in visited:
                return
            visiting.add(node)
            for dep in edges.get(node, []):
                if dep in edges:
                    visit(dep)
            visiting.remove(node)
            visited.add(node)
        for node in roots:
            visit(node)

    def import_spec(self, feature_id, raw):
        if not feature_id or len(feature_id) > 200:
            raise ConfigError("feature id must contain 1 to 200 characters")
        try:
            spec = FeatureSpec.model_validate(raw).model_dump()
        except ValidationError as exc:
            raise ConfigError(f"invalid feature spec: {exc}") from exc
        existing = self.store.feature(feature_id)
        if existing:
            if existing["spec"] != spec:
                raise ConfigError("feature id already has a different immutable spec")
            return existing
        data = {"feature_id": feature_id, "spec": spec, "tasks": {}, "status": "pending"}
        try:
            keys = [t["key"] for t in spec["tasks"]]
            duplicate_keys = len(set(keys)) != len(keys)
            invalid = StageBlocked("duplicate task keys", "AmbiguousDependency") if duplicate_keys else None
            for index, child in enumerate(spec["tasks"]):
                task = {**child, "deps": list(child["depends_on"]), "status": "pending"}
                # Invalid graphs still need distinct membership for every child.
                key = f"{child['key']}:{index}" if duplicate_keys else child["key"]
                data["tasks"][key] = task
                try:
                    name, p = self._mapped(child["repo"])
                    task.update(project=name, base=p.base_branch)
                    if child["issue"]:
                        task["identity"] = self.c.issue_identity(name, child["issue"])
                        issue = self.c.scm(name).get_issue(child["issue"])
                        task["snapshot"] = issue_snapshot(issue)
                        task["deps"] += [self.c.issue_identity(name, n) for n in dependency_numbers(issue.body)]
                    else:
                        if not child["title"].strip() or not child["body"].strip():
                            raise StageBlocked("new tasks require a title and acceptance criteria body", "InvalidSpec")
                        task["deps"] += [self.c.issue_identity(name, n) for n in dependency_numbers(child["body"])]
                except StageBlocked as exc:
                    # Enroll every resolvable child even when a sibling is invalid.
                    invalid = invalid or exc
            if invalid:
                raise invalid
            aliases = {t["identity"]: key for key, t in data["tasks"].items() if t.get("identity")}
            if len(aliases) != sum(bool(t.get("identity")) for t in data["tasks"].values()):
                raise StageBlocked("duplicate issue identities", "AmbiguousDependency")
            for task in data["tasks"].values():
                normalized = [d if d in data["tasks"] else self._canonical_reference(d)
                              for d in task["deps"]]
                task["deps"] = list(dict.fromkeys(aliases.get(d, d) for d in normalized))
            self._validate(data)
            if spec["parent"]:
                parent = self.c.scm(spec["project"]).get_issue(spec["parent"])
                data["parent"] = parent.number
                data["parent_snapshot"] = issue_snapshot(parent)
            self.store.save_feature(feature_id, data)
        except StageBlocked as exc:
            data.update(status="blocked", error_code=exc.code, error=str(exc))
            # Conflicting membership must not overwrite another graph's admission.
            if exc.code == "FeatureConflict":
                raise
            self.store.save_feature(feature_id, data)
        return data

    def _approval(self, data):
        spec = data["spec"]
        p = self._project(spec["project"])
        if p.feature.approval == "approved-spec":
            if not spec["approved"]:
                raise StageBlocked("spec has not been approved", "ApprovalRequired")
            return
        if not data.get("parent"):
            raise StageBlocked("parent must be created and approved", "ApprovalRequired")
        parent = self.c.scm(spec["project"]).get_issue(data["parent"])
        if issue_snapshot(parent) != data["parent_snapshot"]:
            raise StageBlocked("parent requirements changed", "RequirementsChanged")
        if not parent.open or p.feature.approval_label not in parent.labels:
            raise StageBlocked("parent approval label is required", "ApprovalRequired")

    def _create(self, data, key, project, title, body):
        if not self._project(project).feature.tracker_writes:
            raise StageBlocked(f"tracker writes disabled for {project}", "TrackerWritesDisabled")
        token = hashlib.sha256(json.dumps([data["feature_id"], key]).encode()).hexdigest()
        marker = f"<!-- oh-factory feature-task: {token} -->"
        scm = self.c.scm(project)
        found = scm.find_issue(marker)
        expected_body = body + "\n\n" + marker
        if found and (found.title != title or found.body != expected_body):
            raise StageBlocked("marked tracker object changed before reconciliation", "RequirementsChanged")
        return found if found else scm.create_issue(title, expected_body)

    def _materialize(self, data, lease):
        spec = data["spec"]
        if not data.get("parent") and self._project(spec["project"]).feature.approval == "parent-label":
            if not spec["title"].strip() or not spec["body"].strip():
                raise StageBlocked("new parent requires title and approved spec body", "InvalidSpec")
            lease.check()
            parent = self._create(data, None, spec["project"], spec["title"], spec["body"])
            lease.check()
            data.update(parent=parent.number, parent_snapshot=issue_snapshot(parent))
            self.store.save_feature(data["feature_id"], data)
        # Create children before approval, but without ready labels. Persist the
        # membership before any child can be admitted by ordinary delivery.
        for key, task in data["tasks"].items():
            if task.get("identity"):
                continue
            lease.check()
            body = task["body"] + "\n\nFeature: " + data["feature_id"]
            body += "\nDependencies (manifest): " + ", ".join(task["deps"])
            issue = self._create(data, key, task["project"], task["title"], body)
            lease.check()
            task.update(issue=issue.number, identity=self.c.issue_identity(task["project"], issue.number),
                        snapshot=issue_snapshot(issue))
            self.store.save_feature(data["feature_id"], data)

    def _check_requirements(self, task, issue):
        if task.get("snapshot") != issue_snapshot(issue):
            raise StageBlocked("feature child requirements changed since import", "RequirementsChanged")

    def _merged(self, ref):
        name, p, number = self._reference(ref)
        ref = self.c.issue_identity(name, number)
        scm = self.c.scm(name)
        issue = scm.get_issue(number)
        member = self.store.feature_member(ref)
        if member:
            feature_id, key = member
            self._check_requirements(self.store.feature(feature_id)["tasks"][key], issue)
        branch = f"{p.branch_prefix}issue-{number}"
        draft = scm.find_draft(branch)
        if not merged_delivery(draft, p.repo, p.base_branch, branch, issue):
            return False
        saved = self.store.delivery(f"{name}:issue-{number}")
        expected = saved.get("reviewed_sha") if saved else None
        if saved and not expected:
            # Older interrupted publications saved checks/review but not reviewed_sha.
            review = next((r for r in self.store.stages(f"{name}:issue-{number}")
                           if r.stage == "diff_reviewer"), None)
            checks = saved.get("checks") or {}
            if not (review and review.status == "completed" and review.evidence_id
                    and approved(review.output or "") and review.input_sha
                    and checks.get("status") == "passed"
                    and checks.get("sha") == review.input_sha):
                raise StageBlocked("delivery lacks validated exact-head review and checks",
                                   "ReviewEvidenceMissing")
            expected = review.input_sha
        return merged_delivery(draft, p.repo, p.base_branch, branch, issue, expected)

    def admit(self, feature_id, key, issue):
        data = self.store.feature(feature_id)
        if data["status"] == "blocked":
            raise StageBlocked(data["error"], data["error_code"])
        self._validate(data)
        self._approval(data)
        task = data["tasks"][key]
        self._check_requirements(task, issue)
        for dep in task["deps"]:
            ref = data["tasks"][dep].get("identity") if dep in data["tasks"] else dep
            if not ref or not self._merged(ref):
                raise StageBlocked(f"prerequisite has not merged into configured base: {dep}", "DependencyPending")
        return data

    def tick(self, feature_id):
        data = self.store.feature(feature_id)
        if data is None:
            raise ConfigError(f"unknown feature {feature_id!r}")
        if data["status"] == "blocked" and data.get("error_code") != "MRNotReady":
            return data
        try:
            p = self._project(data["spec"]["project"])
        except StageBlocked as exc:
            data.update(status="blocked", error_code=exc.code, error=str(exc))
            self.store.save_feature(feature_id, data)
            return data
        owner, lease_id = uuid.uuid4().hex, f"feature:{feature_id}:scheduler"
        if not self.store.claim(lease_id, owner, p.lease_seconds):
            return data
        with Lease(self.store, lease_id, owner, p.lease_seconds) as lease:
            data = self.store.feature(feature_id)
            if data["status"] == "blocked":
                if data.get("error_code") != "MRNotReady":
                    return data
                # Older schedulers persisted temporary MR preparation as terminal.
                data.update(status="waiting", error=None, error_code=None)
                lease.check()
                self.store.save_feature(feature_id, data)
            try:
                self._validate(data)
                self._materialize(data, lease)
                self._approval(data)
                ready = []
                tasks = list(data["tasks"].items())
                keys = list(data["tasks"])
                if data.get("last_dispatched") in keys:
                    offset = keys.index(data["last_dispatched"]) + 1
                    tasks = tasks[offset:] + tasks[:offset]
                for key, task in tasks:
                    if self._merged(task["identity"]):
                        task.update(status="merged", error=None, error_code=None)
                        continue
                    saved = self.store.delivery(f"{task['project']}:issue-{task['issue']}")
                    if saved and ((saved["status"] == "blocked"
                                   and saved.get("error_code") != "MRNotReady") or
                                  (saved["status"] == "dry-run" and
                                   self._project(task["project"]).publication == "dry-run")):
                        task.update(status=saved["status"], error=saved.get("error"),
                                    error_code=saved.get("error_code"))
                        continue
                    issue = self.c.scm(task["project"]).get_issue(task["issue"])
                    try:
                        self.admit(feature_id, key, issue)
                        if not issue.open or self._project(task["project"]).ready_label not in issue.labels:
                            raise StageBlocked("child ready label is required", "IneligibleIssue")
                    except StageBlocked as exc:
                        task.update(status="waiting", error_code=exc.code, error=str(exc))
                        continue
                    task.update(status="pending", error=None, error_code=None)
                    ready.append((key, task))
                lease.check()
                data.update(status="running" if ready else "waiting", error=None, error_code=None)
                self.store.save_feature(feature_id, data)
                if ready:
                    if self.store.path == ":memory:":
                        raise StageBlocked("parallel features require a persistent state_db", "PersistentStateRequired")
                    with ExitStack() as reservations, ProcessPoolExecutor(
                        max_workers=min(p.feature.max_active, self.c.config.max_active),
                        mp_context=multiprocessing.get_context("spawn"),
                    ) as pool:
                        futures = []
                        for key, task in ready:
                            lease.check()
                            reservation = Delivery(self.c, task["project"]).reserve(task["issue"])
                            if reservation is None:
                                task.update(status="waiting", error_code="CapacityUnavailable",
                                            error="delivery lease or shared capacity unavailable")
                                continue
                            seconds = self._project(task["project"]).lease_seconds
                            reservations.enter_context(Lease(self.store, *reservation, seconds))
                            # Persist rotation before dispatch so recurring polls stay fair after a restart.
                            data["last_dispatched"] = key
                            lease.check()
                            self.store.save_feature(feature_id, data)
                            futures.append((task, pool.submit(
                                _run_child, self.c.config, self.store.path, task["project"], task["issue"],
                                self.c.publisher_env, self.c.executor_factory, self.c.scms,
                                self.c.skip_preflight, reservation,
                            )))
                        for task, future in futures:
                            try:
                                result = future.result()
                            except Exception as exc:
                                task.update(status="blocked", error_code=type(exc).__name__,
                                            error="delivery worker failed; inspect saved stage evidence")
                                continue
                            lease.check()
                            task["status"] = result["status"] if result else "waiting"
                            if result:
                                task.update(error_code=result.get("error_code"), error=result.get("error"))
                data["status"] = "completed" if all(t["status"] == "merged" for t in data["tasks"].values()) else "waiting"
            except StageBlocked as exc:
                data.update(status="waiting" if exc.code in ("ApprovalRequired", "TrackerWritesDisabled", "MRNotReady") else "blocked",
                            error_code=exc.code, error=str(exc))
            lease.check()
            self.store.save_feature(feature_id, data)
        return data
