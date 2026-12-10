"""Issue-to-draft orchestration with immutable check and review inputs."""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import shutil
import os
import signal
import subprocess
import uuid
from pathlib import Path

from .errors import ConfigError, StageBlocked
from .lease import Lease
from .scm import git, validate_draft


def issue_snapshot(issue):
    return hashlib.sha256(json.dumps([issue.title, issue.body]).encode()).hexdigest()


def _fenced(text: str, limit: int) -> str:
    """Return text, truncated to limit characters, inside a fence longer than any backtick run."""
    notice = "\n[truncated; full output is retained in local evidence]"
    if len(text) > limit:
        text = text[:limit] + notice
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def approved(output: str) -> bool:
    """Exactly one verdict, on the final nonblank line; ambiguity rejects."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    verdicts = [line for line in lines if "VERDICT:" in line]
    return bool(lines and lines[-1] == "VERDICT: APPROVE" and verdicts == [lines[-1]])


class Delivery:
    def __init__(self, coordinator, project_name, scm=None):
        self.c, self.store, self.name = coordinator, coordinator.store, project_name
        self.project = coordinator.config.projects.get(project_name)
        if self.project is None or not self.project.scm:
            raise ConfigError(f"project {project_name!r} is not configured for delivery")
        if scm is not None:
            coordinator.scms[project_name] = scm
        self.scm = coordinator.scm(project_name)

    def tick(self):
        for issue in self.scm.eligible_issues(self.project.ready_label):
            if not self._eligible(issue):
                continue
            try:
                self._admit(issue)
            except StageBlocked:
                continue
            job_id = self._job_id(issue.number)
            data = self.store.delivery(job_id)
            if data and (data.get("status") == "published" or (
                data.get("status") == "blocked" and data.get("error_code") != "MRNotReady"
            ) or (
                data.get("status") == "dry-run" and self.project.publication == "dry-run"
            )):
                continue
            result = self.submit(issue.number)
            if result is not None:
                return result
        return None

    def _job_id(self, number):
        return f"{self.name}:issue-{number}"

    def _eligible(self, issue):
        return issue.open and self.project.ready_label in issue.labels

    def _admit(self, issue):
        from .feature import FeatureFactory
        from .dependencies import dependency_numbers
        if not self._eligible(issue):
            raise StageBlocked("issue admission was revoked", "IneligibleIssue")
        factory = FeatureFactory(self.c)
        member = self.store.feature_member(self.c.issue_identity(self.name, issue.number))
        if member:
            return factory.admit(*member, issue)
        factory.check_unregistered(self.name, issue.number)
        if "<!-- oh-factory feature-task:" in issue.body:
            raise StageBlocked("feature issue awaits durable membership reconciliation", "FeatureUnregistered")
        for number in dependency_numbers(issue.body):
            if not factory._merged(self.c.issue_identity(self.name, number)):
                raise StageBlocked("prerequisite has not merged into configured base", "DependencyPending")
        return None

    def _check_requirements(self, issue, data):
        if data.get("issue_snapshot") != issue_snapshot(issue):
            raise StageBlocked(
                "issue title/body changed since intake, or the saved snapshot is missing. The factory will not "
                "publish against stale requirements. Restore the original issue text to continue; "
                "there is no automated re-plan yet (a `retry` command is tracked in issue #15)",
                "RequirementsChanged",
            )

    def _intake(self, number):
        if not isinstance(number, int) or number < 1:
            raise ConfigError("issue number must be a positive integer")
        issue = self.scm.get_issue(number)
        if not self._eligible(issue):
            raise StageBlocked("issue must be open and carry the configured ready label", "IneligibleIssue")
        return issue, self._admit(issue)

    def reserve(self, number):
        """Reserve shared capacity before a feature worker is dispatched."""
        _, feature = self._intake(number)
        return self._reserve(number, feature)

    def _reserve(self, number, feature):
        job_id, owner = self._job_id(number), uuid.uuid4().hex
        p = self.project
        feature_project = self.c.config.projects[feature["spec"]["project"]] if feature else None
        if not self.store.claim(job_id, owner, p.lease_seconds, project=self.name,
                                global_limit=self.c.config.max_active, project_limit=p.max_active,
                                feature_id=feature["feature_id"] if feature else None,
                                feature_limit=feature_project.feature.max_active if feature else None):
            return None
        return job_id, owner

    def submit(self, number, reservation=None):
        issue, feature = self._intake(number)
        reservation = reservation or self._reserve(number, feature)
        if reservation is None:
            return None
        job_id, owner = reservation
        if job_id != self._job_id(number) or not self.store.owns(job_id, owner):
            raise StageBlocked("delivery reservation expired or changed", "LeaseLost")
        p = self.project
        with Lease(self.store, job_id, owner, p.lease_seconds) as lease:
            root = Path(p.workspace).expanduser().resolve() / ".oh-factory-workspaces"
            root.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha256(job_id.encode()).hexdigest()[:24]
            lock_root = (Path(self.store.path).expanduser().resolve().parent / "locks"
                         if self.store.path != ":memory:" else root)
            lock_root.mkdir(parents=True, exist_ok=True)
            with (lock_root / f"{key}.lock").open("w") as lock:
                try:
                    self._admit(issue)
                    # A stalled turn must finish before a new owner touches its checkout.
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return None
                lease.check()
                self.store.begin_run(job_id, self.name, "issue", issue.url)
                data = self.store.delivery(job_id)
                identity = {"repo": p.repo, "base": p.base_branch,
                            "branch": f"{p.branch_prefix}issue-{number}", "issue": issue.url}
                if data is None:
                    data = {**identity, "workspace": str(root / key), "status": "pending",
                            "issue_snapshot": issue_snapshot(issue),
                            "task": f"{issue.title}\n\n{issue.body}\n\nSource: {issue.url}"}
                    self.store.save_delivery(job_id, data)
                try:
                    data.update(status="running", phase="checkout", error=None, error_code=None)
                    self.store.save_delivery(job_id, data)
                    if any(data[k] != v for k, v in identity.items()):
                        raise StageBlocked("delivery repository, base, branch or source changed", "SourceMismatch")
                    self._check_requirements(issue, data)
                    self._deliver(job_id, issue, data, lease)
                except Exception as exc:
                    # A former owner must not overwrite a new owner's state or evidence.
                    lease.check()
                    code = getattr(exc, "code", type(exc).__name__)
                    data.update(status="waiting" if code == "MRNotReady" else "blocked",
                                error=str(exc), error_code=code)
                    self.store.save_delivery(job_id, data)
                    running = [r for r in self.store.stages(job_id) if r.status == "running"]
                    if running:
                        self.store.block(job_id, running[0].stage, data["error_code"], str(exc))
                return {"job_id": job_id, **data}

    def _deliver(self, job_id, issue, data, lease):
        p, workspace = self.project, Path(data["workspace"])
        if not data.get("base_sha"):
            # An interrupted initial clone has no agent work to preserve.
            if workspace.exists():
                shutil.rmtree(workspace)
            self.scm.checkout(workspace, p.base_branch, data["branch"])
            lease.check()
            data["base_sha"] = self._git(workspace, "rev-parse", "HEAD")
            self.store.save_delivery(job_id, data)
        if self._git(workspace, "branch", "--show-current") != data["branch"]:
            raise StageBlocked("workspace is on a different branch", "HeadMismatch")
        data["phase"] = "stages"
        self.store.save_delivery(job_id, data)
        task = data["task"]
        existing_job = self.store.job(job_id)
        if existing_job and (existing_job["project"] != self.name or existing_job["task"] != task
                             or [r.stage for r in self.store.stages(job_id)] != [s.name for s in p.stages]):
            raise StageBlocked("job identity or stage sequence differs from saved job", "SourceMismatch")
        self.store.seed_job(job_id, self.name, task, [
            {"stage": s.name, "role": s.role, "profile": p.roles[s.role].profile,
             "model": p.roles[s.role].model or self.c.config.profiles[p.roles[s.role].profile].model}
            for s in p.stages
        ])

        def run(stage, prompt, peer=None):
            return self.c.execute_stage(
                self.name, job_id, stage, prompt, workspace,
                independent_from=peer, require_independent=stage.endswith("reviewer"), lease=lease,
            )

        spec = run("planner", "Write a scoped implementation spec with acceptance checks.\n\n" + task)
        spec_sha = hashlib.sha256((spec.output or "").encode()).hexdigest()
        self.store.bind_input(job_id, "plan_reviewer", spec_sha)
        plan = run("plan_reviewer", "Review this spec against the issue. Do not edit files.\n"
                   "End with exactly VERDICT: APPROVE or VERDICT: REJECT.\n\n"
                   + task + "\n\nSpec:\n" + (spec.output or ""), spec.model)
        if not approved(plan.output or ""):
            raise StageBlocked("spec review rejected or malformed", "ReviewRejected")
        implementation = run("implementer", "Implement the approved spec and run its checks. Leave your changes "
                             "uncommitted in the working tree; do not commit, push, or change git config.\n\n" + task + "\n\nSpec:\n" + (spec.output or ""))
        self._commit_work(workspace, job_id)
        sha = self._head(workspace)
        self._clean(workspace)
        self._git(workspace, "merge-base", "--is-ancestor", data["base_sha"], sha)
        diff = self._git(workspace, "diff", data["base_sha"], sha, "--")
        if not diff:
            raise StageBlocked("implementation has no changes", "EmptyDiff")
        data["phase"] = "checks"
        self.store.save_delivery(job_id, data)
        checks = data.get("checks")
        if checks and (checks["sha"] != sha or checks["commands"] != p.checks):
            raise StageBlocked("HEAD or configured checks differ from saved check input", "HeadMismatch")
        if not checks or checks["status"] != "passed":
            # Persist the input first. A crash can rerun checks only at this SHA.
            checks = {"sha": sha, "commands": list(p.checks), "status": "running", "results": []}
            data["checks"] = checks
            self.store.save_delivery(job_id, data)
            for command in p.checks:
                lease.check()
                try:
                    process = subprocess.Popen(command, shell=True, cwd=workspace, env=self.c.agent_env,
                                               text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                               start_new_session=True)
                    stdout, stderr = process.communicate(timeout=p.check_timeout)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate()
                    checks["status"] = "failed"
                    self.store.save_delivery(job_id, data)
                    raise StageBlocked(f"check timed out: {command}", "CheckFailed") from None
                lease.check()
                checks["results"].append({"command": command, "exit_code": process.returncode,
                                          "stdout": stdout, "stderr": stderr})
                if process.returncode:
                    checks["status"] = "failed"
                    self.store.save_delivery(job_id, data)
                    raise StageBlocked(f"check failed: {command}", "CheckFailed")
            if self._head(workspace) != sha:
                raise StageBlocked("HEAD changed during checks", "HeadMismatch")
            self._clean(workspace)
            checks["status"] = "passed"
            self.store.save_delivery(job_id, data)
        self.store.bind_input(job_id, "diff_reviewer", sha)
        review = run("diff_reviewer", "Review the exact commit below against the issue and approved spec. "
                     "Do not edit files or commits. End with exactly VERDICT: APPROVE or VERDICT: REJECT.\n\n"
                     + task + "\n\nSpec:\n" + (spec.output or "") + f"\n\nCommit: {sha}\nDiff:\n{diff}"
                     + "\n\nChecks:\n" + json.dumps(checks), implementation.model)
        if not approved(review.output or ""):
            raise StageBlocked("diff review rejected or malformed", "ReviewRejected")
        self._gate(workspace, sha, review, checks, lease)
        # Admission can be revoked while an agent is running.
        current_issue = self.scm.get_issue(issue.number)
        if not self._eligible(current_issue):
            raise StageBlocked("issue admission was revoked", "IneligibleIssue")
        self._check_requirements(current_issue, data)
        self._admit(current_issue)
        # Persist the immutable approval before any provider write can interrupt us.
        data["reviewed_sha"] = sha
        self.store.save_delivery(job_id, data)
        if p.publication == "dry-run":
            data.update(status="dry-run", reviewed_sha=sha, error=None, error_code=None)
            self.store.save_delivery(job_id, data)
            return
        data["phase"] = "publication"
        self.store.save_delivery(job_id, data)
        existing = self.scm.find_draft(data["branch"])
        if existing:
            validate_draft(existing, p.repo, p.base_branch, data["branch"], issue)
        remote = self.scm.remote_head(data["branch"])
        # This slice publishes one immutable implementation; no remote edits are adopted.
        if remote not in (None, sha) or (existing and (existing.sha != sha or remote != existing.sha)):
            raise StageBlocked("remote branch differs from reviewed SHA", "HeadMismatch")
        results = checks["results"]
        per_check = max(500, 12_000 // max(1, len(results)))
        check_output = "\n\n".join(
            f"`{r['command']}` (exit {r['exit_code']}):\n"
            + _fenced(f"{r.get('stdout', '')}{r.get('stderr', '')}", per_check)
            for r in results
        )
        # Each section is bounded and fenced on its own, so truncation can never leave a code
        # block open or drop a later section.
        summary = (f"Spec:\n{_fenced(spec.output or '', 15_000)}\n\n"
                   f"Check output:\n{check_output}\n\n"
                   f"Review:\n{_fenced(review.output or '', 15_000)}")
        stages = self.store.stages(job_id)
        check_summary = "\n".join(
            f"- {'PASS' if r['exit_code'] == 0 else 'FAIL'}: `{r['command']}`"
            for r in checks["results"]
        )
        evidence = ", ".join(f"{r.stage}: `{r.evidence_id}`" for r in stages)
        models = ", ".join(f"{r.role}={r.model}" for r in stages)
        body = (f"{summary}\n\n---\n\n<!-- oh-factory issue: {issue.url} -->\nCloses {issue.url}\n\n"
                f"Reviewed commit: `{sha}`\n\nChecks:\n{check_summary}\n\nEvidence: {evidence}\n\n"
                f"AI-assisted by OpenHands factory (roles/models used): {models}.")
        if len(body) > 65_536:
            raise StageBlocked("PR metadata exceeds the body limit; shorten check commands or model IDs "
                               "before retrying", "PRBodyTooLarge")
        self._gate(workspace, sha, review, checks, lease)
        self._admit(self.scm.get_issue(issue.number))
        if remote != sha:
            self.scm.push(workspace, data["branch"], sha, remote)
        self._gate(workspace, sha, review, checks, lease)
        self._admit(self.scm.get_issue(issue.number))
        draft = self.scm.publish(issue, p.base_branch, data["branch"], sha, body)
        lease.check()
        validate_draft(draft, p.repo, p.base_branch, data["branch"], issue)
        if draft.sha != sha:
            raise StageBlocked("published draft differs from reviewed SHA", "HeadMismatch")
        data.update(status="published", reviewed_sha=sha, draft_url=draft.url,
                    draft_number=draft.number, error=None, error_code=None)
        self.store.save_delivery(job_id, data)

    def _git(self, workspace, *args):
        return git(workspace, *args, env=self.c.agent_env)

    def _commit_work(self, workspace, job_id):
        """Commit the implementer's working-tree changes with the coordinator's identity.

        Idempotent: a clean tree (already committed, or a restart after this step) is left as is.
        """
        if self._git(workspace, "status", "--porcelain", "--untracked-files=all"):
            self._git(workspace, "add", "-A")
            self._git(workspace, "commit", "-m", f"Implement {job_id}")

    def _head(self, workspace):
        return self._git(workspace, "rev-parse", "HEAD")

    def _clean(self, workspace):
        if self._git(workspace, "status", "--porcelain", "--untracked-files=all"):
            raise StageBlocked("workspace must be clean", "DirtyWorkspace")

    def _gate(self, workspace, sha, review, checks, lease):
        lease.check()
        if self._head(workspace) != sha or review.input_sha != sha or checks["sha"] != sha:
            raise StageBlocked("HEAD differs from checked/reviewed SHA", "HeadMismatch")
        if review.status != "completed" or not approved(review.output or "") or checks["status"] != "passed":
            raise StageBlocked("checks and exact-head approval are required", "PublicationBlocked")
        self._clean(workspace)
