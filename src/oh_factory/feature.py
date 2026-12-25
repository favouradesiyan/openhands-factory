"""Durable feature graphs coordinating the existing issue-to-draft pipeline."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import re
import uuid
from concurrent.futures import CancelledError, ProcessPoolExecutor
from contextlib import ExitStack, suppress

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .dependencies import dependency_numbers
from .delivery import Delivery, approved, issue_snapshot
from .errors import ConfigError, StageBlocked, StateReconciliationError
from .lease import Lease
from .scm import merged_delivery


class ChildSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    repo: str
    project: str | None = None
    issue: int | None = Field(default=None, ge=1)
    title: str = ""
    body: str = ""
    depends_on: list[str] = Field(default_factory=list)


class FeatureSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str
    jira: dict | None = None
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


class _SavedFeatureStop(StateReconciliationError):
    """Keep the child's diagnostic primary until all scheduler leases have exited."""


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
                if (p.scm == "gitlab" and task.get("issue") == number
                        and task.get("project") == project and task.get("identity")
                        and task["identity"] != self.c.issue_identity(project, number)):
                    raise StageBlocked("saved feature belongs to a different numeric GitLab project",
                                       "SourceMismatch")
                if (task.get("issue") == number and not task.get("identity")
                        and task["repo"] in aliases):
                    raise StageBlocked("feature child awaits durable membership reconciliation",
                                       "FeatureReconciliationRequired")

    def _canonical_reference(self, ref):
        name, _, number = self._reference(ref)
        return self.c.issue_identity(name, number)

    def _bind_destination(self, data, name):
        if self._project(name).scm == "gitlab":
            destination = self.c.scm(name).canonical_repo
            if data.setdefault("destinations", {}).setdefault(name, destination) != destination:
                raise StageBlocked("GitLab destination changed during feature import", "SourceMismatch")

    def _check_destinations(self, data):
        names = {data["spec"]["project"], *(task["project"] for task in data["tasks"].values())}
        saved = data.get("destinations", {})
        for name in names | saved.keys():
            p = self._project(name)
            if p.scm == "gitlab" or name in saved:
                if p.scm != "gitlab" or saved.get(name) != self.c.scm(name).canonical_repo:
                    raise StageBlocked("feature GitLab destination is missing or changed; reconcile "
                                       "the original numeric project without replacing saved work",
                                       "SourceMismatch")

    def _validate(self, data):
        tasks = data["tasks"]
        self._project(data["spec"]["project"])
        self._check_destinations(data)
        if data["spec"].get("jira"):
            from .jira import validate_saved_route
            validate_saved_route(self, data)
        for task in tasks.values():
            if data["spec"].get("jira"):
                name, p = task["project"], self._project(task["project"])
                if task.get("identity") and self.c.issue_identity(name, task["issue"]) != task["identity"]:
                    raise StageBlocked("Jira mirror identity changed", "SourceMismatch")
            elif task.get("identity"):
                name, p, _ = self._reference(task["identity"])
            elif task["project"] in data.get("destinations", {}):
                name, p = task["project"], self._project(task["project"])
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
                    elif fid == data["feature_id"]:
                        edges[node].append(self._canonical_reference(dep))
                    else:
                        # Persisted imports already store canonical external references.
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

    def import_spec(self, feature_id, raw, *, jira=False):
        if not feature_id or len(feature_id) > 200:
            raise ConfigError("feature id must contain 1 to 200 characters")
        try:
            spec = FeatureSpec.model_validate(raw).model_dump()
        except ValidationError as exc:
            raise ConfigError(f"invalid feature spec: {exc}") from exc
        if not jira and (spec["jira"] is not None or any(t["project"] is not None for t in spec["tasks"])):
            raise ConfigError("Jira provenance and mapped project require Jira intake")
        existing = None if jira else self.store.feature(feature_id)
        if existing:
            if FeatureSpec.model_validate(existing["spec"]).model_dump() != spec:
                raise ConfigError("feature id already has a different immutable spec")
            return existing
        data = {"feature_id": feature_id, "spec": spec, "tasks": {}, "status": "pending"}
        try:
            keys = [t["key"] for t in spec["tasks"]]
            duplicate_keys = len(set(keys)) != len(keys)
            invalid = StageBlocked("duplicate task keys", "AmbiguousDependency") if duplicate_keys else None
            try:
                self._bind_destination(data, spec["project"])
            except StageBlocked as exc:
                invalid = invalid or exc
            for index, child in enumerate(spec["tasks"]):
                task = {**child, "deps": list(child["depends_on"]), "status": "pending"}
                # Invalid graphs still need distinct membership for every child.
                key = f"{child['key']}:{index}" if duplicate_keys else child["key"]
                data["tasks"][key] = task
                try:
                    if jira:
                        name = child["project"]
                        p = self._project(name)
                    else:
                        name, p = self._mapped(child["repo"])
                    task.update(project=name, base=p.base_branch)
                    self._bind_destination(data, name)
                    if child["issue"]:
                        task["identity"] = self.c.issue_identity(name, child["issue"])
                        issue = self.c.scm(name).get_issue(child["issue"])
                        task["snapshot"] = issue_snapshot(issue)
                        if not jira:
                            task["deps"] += [self.c.issue_identity(name, n) for n in dependency_numbers(issue.body)]
                    else:
                        if not child["title"].strip() or not child["body"].strip():
                            raise StageBlocked("new tasks require a title and acceptance criteria body", "InvalidSpec")
                        if not jira:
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
            if not jira:
                self.store.save_feature(feature_id, data)
        except StageBlocked as exc:
            data.update(status="blocked", error_code=exc.code, error=str(exc))
            # Conflicting membership must not overwrite another graph's admission.
            if jira or exc.code == "FeatureConflict":
                raise
            self.store.save_feature(feature_id, data)
        return data

    def _approval(self, data):
        self._check_destinations(data)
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

    def _mirror_details(self, data, key):
        spec = data["spec"]
        if key is None:
            return spec["project"], spec["title"], spec["body"]
        task = data["tasks"][key]
        body = task["body"] + "\n\nFeature: " + data["feature_id"]
        body += "\nDependencies (manifest): " + ", ".join(task["deps"])
        return task["project"], task["title"], body

    def _mirror_policy(self, data, project):
        if data["status"] == "blocked" and data.get("error_code") not in {
            "MirrorCreateRejected", "MirrorCreateUncertain",
        }:
            raise StageBlocked(data["error"], data["error_code"])
        self._validate(data)
        p = self._project(project)
        if not p.feature.tracker_writes:
            raise StageBlocked(f"tracker writes disabled for {project}", "TrackerWritesDisabled")
        return p

    def _mirror(self, data, key, lease=None, *, confirmed=None):
        fid = data["feature_id"]
        slot = key or ""
        saved = self.store.feature(fid)
        project, title, body = self._mirror_details(saved, key)
        if key is None and (not title.strip() or not body.strip()):
            raise StageBlocked("new parent requires title and approved spec body", "InvalidSpec")
        p = self._mirror_policy(saved, project)
        target = self.c.issue_identity(project, 1)
        attempt_target = json.dumps([project, target, p.base_branch])
        attempt = self.store.pending_mirror(fid, slot)
        if (attempt and attempt["target"] != attempt_target) or (confirmed and (
            not attempt or attempt["token"] != confirmed[0]
        )):
            raise StageBlocked("mirror attempt or configured destination changed", "SourceMismatch")
        if lease:
            lease.check()
        token = hashlib.sha256(json.dumps([fid, key]).encode()).hexdigest()
        marker = f"<!-- oh-factory feature-task: {token} -->"
        scm = self.c.scm(project)
        found = scm.find_issue(marker)
        if saved["spec"].get("jira") and p.scm == "gitlab":
            # Quote every physical line so Jira prose cannot execute GitLab quick actions.
            body = "\n".join("> " + line for line in body.splitlines())
        expected_body = body + "\n\n" + marker
        if found and (found.title != title or found.body != expected_body):
            raise StageBlocked("marked tracker object changed before reconciliation", "RequirementsChanged")
        self._mirror_policy(self.store.feature(fid), project)
        if lease:
            lease.check()
        attempt_token = attempt["token"] if attempt else None
        if not found:
            if confirmed:
                self.store.settle_mirror(fid, attempt_token, "confirmed-unsent", confirmed[1], lease=lease)
                return
            if attempt:
                raise StageBlocked("mirror create is uncertain; reconcile its exact marker or token",
                                   "MirrorCreateUncertain")
            attempt_token = self.store.start_mirror(fid, slot, attempt_target, lease=lease)
            if lease:
                lease.check()
            try:
                found = scm.create_issue(title, expected_body)
            except StageBlocked as exc:
                if attempt_token and exc.code == "MirrorCreateRejected":
                    self.store.settle_mirror(fid, attempt_token, "rejected", "HTTP 422", lease=lease)
                elif attempt_token and exc.code != "MirrorCreateUncertain":
                    raise StageBlocked("tracker mirror create outcome is uncertain",
                                       "MirrorCreateUncertain") from None
                raise
        if lease:
            lease.check()
        self._mirror_policy(self.store.feature(fid), project)
        if key is None:
            data.update(parent=found.number, parent_snapshot=issue_snapshot(found))
        else:
            data["tasks"][key].update(issue=found.number, identity=self.c.issue_identity(project, found.number),
                                     snapshot=issue_snapshot(found))
        self.store.save_feature(fid, data, lease=lease,
                                mirror=(attempt_token, "bound") if attempt_token else None)

    def _materialize(self, data, lease):
        fid = data["feature_id"]
        with self.store.feature_guard(fid):
            lease.check()
            saved = self.store.feature(fid)
            data.clear()
            data.update(saved)
            spec = data["spec"]
            if not data.get("parent") and self._project(spec["project"]).feature.approval == "parent-label":
                self._mirror(data, None, lease)
            # Mirrors carry no ready labels. A bound child still needs normal admission.
            for key, task in data["tasks"].items():
                if not task.get("identity"):
                    self._mirror(data, key, lease)

    def reconcile_mirror(self, feature_id, task, token, *, confirmed_unsent):
        if not confirmed_unsent.strip() or len(confirmed_unsent) > 200:
            raise ConfigError("supply an incident reference confirming the request was never sent")
        owner = uuid.uuid4().hex
        lease_id = f"feature:{feature_id}:scheduler"
        with self.store.feature_guard(feature_id):
            data = self.store.feature(feature_id)
            key = None if task == "@parent" else task
            if not data or (key is not None and key not in data["tasks"]):
                raise ConfigError("unknown feature or task")
            if not self.store.claim(lease_id, owner, self._project(data["spec"]["project"]).lease_seconds):
                raise StageBlocked("wait for the active feature scheduler to drain", "LeaseActive")
            with Lease(self.store, lease_id, owner, self._project(data["spec"]["project"]).lease_seconds) as lease:
                self._mirror(data, key, lease, confirmed=(token, confirmed_unsent))
        return self.store.feature(feature_id)

    def _check_requirements(self, task, issue):
        if task.get("snapshot") != issue_snapshot(issue):
            raise StageBlocked("feature child requirements changed since import", "RequirementsChanged")

    def _merged(self, ref):
        name, p, number = self._reference(ref)
        ref = self.c.issue_identity(name, number)
        scm = self.c.scm(name)
        Delivery(self.c, name)._check_destination(number)
        issue = scm.get_issue(number)
        member = self.store.feature_member(ref)
        if member:
            feature_id, key = member
            owner = self.store.feature(feature_id)
            if owner["status"] == "blocked":
                raise StageBlocked(owner["error"], owner["error_code"])
            self._validate(owner)
            self._check_requirements(owner["tasks"][key], issue)
        branch = f"{p.branch_prefix}issue-{number}"
        draft = scm.find_draft(branch)
        if not merged_delivery(draft, p.repo, p.base_branch, branch, issue):
            return False
        saved = self.store.delivery(f"{name}:issue-{number}")
        if saved:
            Delivery(self.c, name)._check_checkout_source(saved)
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
        if member:
            self.require_unblocked(member[0])
        return merged_delivery(draft, p.repo, p.base_branch, branch, issue, expected)

    def prerequisite_refs(self, data, key):
        return [(dep, data["tasks"][dep].get("identity") if dep in data["tasks"] else dep)
                for dep in data["tasks"][key]["deps"]]

    def require_unblocked(self, feature_id):
        data = self.store.feature(feature_id)
        if data["status"] == "blocked":
            raise StageBlocked(data["error"], data["error_code"])
        return data

    def admit(self, feature_id, key, issue):
        data = self.require_unblocked(feature_id)
        self._validate(data)
        self._approval(data)
        task = data["tasks"][key]
        self._check_requirements(task, issue)
        for dep, ref in self.prerequisite_refs(data, key):
            if not ref or not self._merged(ref):
                raise StageBlocked(f"prerequisite has not merged into configured base: {dep}", "DependencyPending")
        return self.require_unblocked(feature_id)

    def tick(self, feature_id):
        data = self.store.feature(feature_id)
        if data is None:
            raise ConfigError(f"unknown feature {feature_id!r}")
        if data["status"] == "blocked" and data.get("error_code") not in {"MRNotReady", "MirrorCreateRejected", "MirrorCreateUncertain"}:
            return data
        try:
            p = self._project(data["spec"]["project"])
        except StageBlocked as exc:
            try:
                return self.store.block_feature_if_current(feature_id, data, exc.code, str(exc))
            except StageBlocked as blocked:
                if blocked.code != "LeaseActive":
                    raise
                return self.store.feature(feature_id)
        owner, lease_id = uuid.uuid4().hex, f"feature:{feature_id}:scheduler"
        if not self.store.claim(lease_id, owner, p.lease_seconds):
            return data
        with suppress(_SavedFeatureStop), Lease(self.store, lease_id, owner, p.lease_seconds) as lease:
            data = self.store.feature(feature_id)
            if data["status"] == "blocked":
                if data.get("error_code") not in {"MRNotReady", "MirrorCreateRejected", "MirrorCreateUncertain"}:
                    return data
                # Older schedulers persisted temporary MR preparation as terminal.
                data.update(status="waiting", error=None, error_code=None)
                lease.check()
                self.store.save_feature(feature_id, data, lease=lease)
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
                                   and saved.get("error_code") != "MRNotReady"
                                   and not (saved.get("recovery") and saved.get("error_code") is None)) or
                                  (saved["status"] == "dry-run" and
                                   self._project(task["project"]).publication == "dry-run")):
                        task.update(status=saved["status"], error=saved.get("error"),
                                    error_code=saved.get("error_code"))
                        continue
                    issue = self.c.scm(task["project"]).get_issue(task["issue"])
                    try:
                        self.store.check_delivery_id(f"{task['project']}:issue-{task['issue']}")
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
                self.store.save_feature(feature_id, data, lease=lease)
                if ready:
                    if self.store.path == ":memory:":
                        raise StageBlocked("parallel features require a persistent state_db", "PersistentStateRequired")
                    with ExitStack() as reservations, ProcessPoolExecutor(
                        max_workers=min(p.feature.max_active, self.c.config.max_active),
                        mp_context=multiprocessing.get_context("spawn"),
                    ) as pool:
                        futures = []
                        dispatch_error = None
                        try:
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
                                self.store.save_feature(feature_id, data, lease=lease)
                                with self.store.feature_guard(feature_id):
                                    Delivery(self.c, task["project"])._intake(task["issue"])
                                    lease.check()
                                    futures.append((task, pool.submit(
                                        _run_child, self.c.config, self.store.path, task["project"], task["issue"],
                                        self.c.publisher_env, self.c.executor_factory, self.c.scms,
                                        self.c.skip_preflight, reservation,
                                    )))
                        except Exception as exc:
                            dispatch_error = exc

                        # No state reads until every submitted worker has settled.
                        child_lost = None
                        for task, future in futures:
                            try:
                                # result() would raise a child's interrupt as if it were the scheduler's.
                                exc = future.exception()
                            except CancelledError as cancelled:
                                exc = cancelled
                            if isinstance(exc, StateReconciliationError):
                                task.update(status="blocked", error_code="StateReconciliationError", error=str(exc))
                                data.update(status="blocked", error_code=task["error_code"], error=str(exc))
                                continue
                            if exc is not None:
                                if isinstance(exc, StageBlocked) and exc.code == "LeaseLost":
                                    child_lost = exc
                                    task.update(status="blocked", error_code=exc.code, error=str(exc))
                                    continue
                                task.update(status="blocked", error_code=type(exc).__name__,
                                            error="delivery worker failed; inspect saved stage evidence")
                                continue
                            result = future.result()
                            task["status"] = result["status"] if result else "waiting"
                            if result:
                                task.update(error_code=result.get("error_code"), error=result.get("error"))
                        if isinstance(dispatch_error, StageBlocked) and dispatch_error.code == "LeaseLost":
                            raise dispatch_error
                        if data.get("error_code") == "StateReconciliationError":
                            # Collect every child before releasing reservations or reporting the stop.
                            try:
                                lease.check()
                                self.store.save_feature(feature_id, data, lease=lease)
                            except StageBlocked:
                                raise
                            except Exception as failure:
                                raise StateReconciliationError(
                                    f"{data['error']} Cannot confirm feature stop ({type(failure).__name__}). "
                                    "Inspect feature state before retrying."
                                ) from failure
                            raise _SavedFeatureStop(data["error"])
                        if child_lost is not None:
                            raise child_lost
                        lease.check()
                        if dispatch_error is not None:
                            if futures and not isinstance(dispatch_error, StageBlocked):
                                self.store.save_feature(feature_id, data, lease=lease)
                            raise dispatch_error
                data["status"] = "completed" if all(t["status"] == "merged" for t in data["tasks"].values()) else "waiting"
            except StageBlocked as exc:
                if exc.code == "LeaseLost" or data.get("error_code") == "StateReconciliationError":
                    raise  # Do not overwrite a refused feature stop.
                # Jira source blocks are projected separately from scheduler progress.
                source = data["spec"].get("jira")
                row = self.store.jira_source(source["site"], source["root_id"]) if source else None
                if row and row["block_code"]:
                    return self.store.feature(feature_id)
                data.update(status="waiting" if exc.code in ("ApprovalRequired", "TrackerWritesDisabled", "MRNotReady", "JiraSiteDisabled", "HierarchyIncomplete") else "blocked",
                            error_code=exc.code, error=str(exc))
            lease.check()
            self.store.save_feature(feature_id, data, lease=lease)
        if data.get("error_code") == "StateReconciliationError":
            return data
        return self.store.feature(feature_id)
