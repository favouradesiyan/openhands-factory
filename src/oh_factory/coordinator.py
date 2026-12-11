"""Single coordinator: runs a job's stages in order, resumable from SQLite."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path

from .auth import check_profile
from .config import ApiProfile, FactoryConfig, Profile
from .errors import ConfigError, StageBlocked
from .executors import AcpExecutor, ApiExecutor, Executor
from .state import StateStore, StageRow
from .environment import agent_environment

ExecutorFactory = Callable[[str, Profile, Mapping[str, str]], Executor]


def default_executor_factory(name: str, profile: Profile, env: Mapping[str, str]) -> Executor:
    if isinstance(profile, ApiProfile):
        return ApiExecutor(name, profile, env=env)
    return AcpExecutor(name, profile, env=env)


def render(template: str, **values: str) -> str:
    """Substitute {name} placeholders in one pass, so inserted values stay literal."""
    return re.sub(
        r"\{(" + "|".join(map(re.escape, values)) + r")\}",
        lambda m: values[m.group(1)],
        template,
    )


class Coordinator:
    def __init__(
        self,
        config: FactoryConfig,
        store: StateStore,
        executor_factory: ExecutorFactory = default_executor_factory,
        env: Mapping[str, str] | None = None,
        skip_preflight: bool = False,
        scms: dict | None = None,
    ):
        self.config, self.store = config, store
        self.executor_factory = executor_factory
        self.publisher_env = dict(os.environ if env is None else env)
        publisher_vars = {p.token_env for p in config.projects.values() if p.token_env}
        publisher_vars |= {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GITLAB_TOKEN", "GL_TOKEN"}
        publisher_vars |= config.jira_credential_vars
        secrets = {source[k] for source in (os.environ, self.publisher_env)
                   for k in publisher_vars if source.get(k)}
        self.env = {k: v for k, v in self.publisher_env.items()
                    if k not in publisher_vars and v not in secrets and not k.startswith("GIT_CONFIG_")}
        self.agent_env = {k: v for k, v in os.environ.items()
                          if k not in publisher_vars and v not in secrets and not k.startswith("GIT_CONFIG_")}
        self.agent_env.update(self.env)
        self.skip_preflight = skip_preflight
        self.store.capture_environment(os.environ, self.publisher_env, self.agent_env)


        jira_values = {self.publisher_env[k] for k in config.jira_credential_vars if self.publisher_env.get(k)}
        self.jira_env = {k: self.publisher_env[k] for k in config.jira_credential_vars if k in self.publisher_env}
        self.publisher_env = {k: v for k, v in self.publisher_env.items()
                              if k not in config.jira_credential_vars and v not in jira_values}

        self.scms = {} if scms is None else dict(scms)

    def scm(self, project_name):
        from .scm import GitHub
        from .gitlab import GitLab
        if project_name not in self.scms:
            p = self.config.projects[project_name]
            if p.scm == "gitlab":
                self.scms[project_name] = GitLab(
                    p.repo, p.token_env, p.gitlab_api_url, self.publisher_env, self.agent_env,
                )
            else:
                self.scms[project_name] = GitHub(p.repo, p.token_env, self.publisher_env, self.agent_env)
        selected = self.scms[project_name]
        if isinstance(selected, GitLab):
            canonical = selected.canonical_repo
            for name, other in self.config.projects.items():
                if name == project_name or other.scm != "gitlab" or other.gitlab_api_url != selected.api_url:
                    continue
                if name not in self.scms:
                    self.scms[name] = GitLab(other.repo, other.token_env, other.gitlab_api_url,
                                            self.publisher_env, self.agent_env)
                if self.scms[name].canonical_repo == canonical:
                    raise StageBlocked("GitLab project resolves to multiple configured mappings",
                                       "RepoMappingMissing")
        return selected

    def issue_identity(self, project_name, number):
        project = self.config.projects[project_name]
        if project.scm == "gitlab" and self.store.has_legacy_gitlab_members():
            raise StageBlocked("Saved GitLab feature identities lack an instance; reconcile legacy feature "
                               "membership before delivery", "FeatureReconciliationRequired")
        repo = self.scm(project_name).canonical_repo if project.scm == "gitlab" else project.repo
        return f"{project.scm}:{repo}#{number}"

    def run_job(self, project_name: str, job_id: str, task: str) -> list[StageRow]:
        """Seed (idempotently) and run the job; completed stages are skipped."""
        project = self.config.projects.get(project_name)
        if project is None:
            raise ConfigError(f"unknown project {project_name!r}")
        existing = self.store.job(job_id)
        if existing and existing["project"] != project_name:
            raise ConfigError(
                f"job {job_id!r} belongs to project {existing['project']!r}"
            )
        stored = [r.stage for r in self.store.stages(job_id)]
        configured = [s.name for s in project.stages]
        if stored and stored != configured:
            raise ConfigError(
                f"job {job_id!r} was started with stages {stored}, but the config now "
                f"has {configured}. Use a new job id after changing the stage sequence."
            )
        self.store.seed_job(
            job_id,
            project_name,
            task,
            [
                {
                    "stage": s.name,
                    "role": s.role,
                    "profile": project.roles[s.role].profile,
                    "model": project.roles[s.role].model
                    or getattr(self.config.profiles[project.roles[s.role].profile], "model", None),
                }
                for s in project.stages
            ],
            source_kind="manual",
        )
        stored_task = self.store.job(job_id)["task"]
        if stored_task != task:
            raise ConfigError(
                f"job {job_id!r} already exists with a different task; "
                f"use a new job id or the original task text"
            )
        rows = self.store.stages(job_id)
        if rows and all(r.status == "completed" for r in rows):
            self.store.finish_run(job_id, "completed")
            return rows
        self.store.begin_run(job_id, project_name)
        workspace = Path(project.workspace).expanduser().resolve()
        rows = {r.stage: r for r in self.store.stages(job_id)}
        previous: StageRow | None = None
        for stage in project.stages:
            row = rows[stage.name]
            if row.status == "completed":
                previous = row
                continue
            try:
                prompt = render(
                    stage.prompt, task=task,
                    previous_stage=previous.stage if previous else "",
                    previous_output=(previous.output or "") if previous else "",
                )
                self.execute_stage(project_name, job_id, stage.name, prompt, workspace)
            except StageBlocked as exc:
                self.store.block(job_id, stage.name, exc.code, str(exc))
                break
            except Exception as exc:  # persist, then stop: one stage at a time
                self.store.block(
                    job_id, stage.name, type(exc).__name__, f"{type(exc).__name__}: {exc}"
                )
                break
            previous = next(r for r in self.store.stages(job_id) if r.stage == stage.name)
        rows = self.store.stages(job_id)
        blocked = next((r for r in rows if r.status == "blocked"), None)
        self.store.finish_run(job_id, "blocked" if blocked else "completed",
                              blocked.error_code if blocked else None, blocked.error if blocked else None)
        return rows

    def execute_stage(self, project_name, job_id, stage, prompt, workspace,
                      independent_from=None, require_independent=False, lease=None,
                      executor_factory=None, require_effective_model=False, discovery_retry=False,
                      independent_conversation=None, discovery_metadata=None):
        row = next(r for r in self.store.stages(job_id) if r.stage == stage)
        if row.status != "completed":
            if row.status == "running":
                self.store.mark_interrupted(job_id, stage)
            assignment = self.config.projects[project_name].roles[row.role]
            self.store.reassign(
                job_id, stage, assignment.profile,
                assignment.model or self.config.profiles[assignment.profile].model,
            )
            row = next(r for r in self.store.stages(job_id) if r.stage == stage)
        defer_assignment = (discovery_retry and stage == "verifier" and row.status != "completed"
                            and executor_factory and require_effective_model and independent_conversation)
        if require_independent and (
            not independent_from or not row.model or (independent_from == row.model and not defer_assignment)
        ):
            raise StageBlocked("independent review requires different known model IDs", "ModelConflict")
        if row.status == "completed":
            if require_effective_model:
                from .discovery import model_proof
                attempts = [a for a in self.store.attempt_log(job_id, stage) if a["outcome"] == "completed"
                            and f"{job_id}:{stage}:{a['attempt']}" == row.evidence_id]
                proof = model_proof(json.loads(attempts[-1]["detail"]).get("usage", {}), row.conversation_id) if attempts else None
                if (not proof or proof["model"] != row.model or require_independent and (
                        proof["model"].rsplit("/", 1)[-1].lower() == independent_from.rsplit("/", 1)[-1].lower()
                        or row.conversation_id == independent_conversation)):
                    raise StageBlocked("cached discovery lacks independent runtime provenance", "ModelConflict")
            return row
        profile = self.config.profiles[row.profile]
        if not self.skip_preflight and executor_factory is None:
            check_profile(row.profile, profile, self.env)
        if lease:
            lease.check()
        self.store.start_attempt(job_id, stage)
        persistence_dir = Path(self.store.path).parent / "conversations" \
            if self.store.path != ":memory:" else None
        try:
            with agent_environment(self.agent_env):
                result = (executor_factory or self.executor_factory)(row.profile, profile, self.agent_env).run_stage(
                    prompt, workspace, assignment.model or profile.model,
                    lambda cid: self.store.record_conversation(job_id, stage, cid), persistence_dir,
                )
        except BaseException as exc:
            if lease:
                lease.check()
            if hasattr(exc, "stage_metadata"):
                self.store.stage_metadata(job_id, stage, exc.stage_metadata)
            raise
        if lease:
            lease.check()
        if require_effective_model:
            from .discovery import model_proof

            proof = model_proof(result.metadata, result.conversation_id)
            if discovery_metadata is not None:
                discovery_metadata.update(model_proof=proof, conversation_id=result.conversation_id)
            if not proof:
                raise StageBlocked("discovery requires a reported effective model", "ModelConflict")
            result.metadata["configured_model"] = result.metadata.get("model")
            result.metadata["model"] = proof["model"]
            if require_independent and (
                proof["model"].rsplit("/", 1)[-1].lower() == independent_from.rsplit("/", 1)[-1].lower()
                or result.conversation_id == independent_conversation
            ):
                raise StageBlocked("effective verifier model and conversation must be independent", "ModelConflict")
        self.store.stage_metadata(job_id, stage, result.metadata)
        effective = next(r for r in self.store.stages(job_id) if r.stage == stage).model
        if require_independent and (not effective or effective == independent_from):
            raise StageBlocked("effective reviewer model is not independent", "ModelConflict")
        evidence = {**result.evidence, "input_sha": row.input_sha, "model": effective,
                    "usage": result.metadata}
        self.store.complete(job_id, stage, result.output, evidence)
        return next(r for r in self.store.stages(job_id) if r.stage == stage)

    def tick(self, project_name, scm=None):
        from .delivery import Delivery
        return Delivery(self, project_name, scm).tick()

    def submit(self, project_name, issue_number, scm=None):
        from .delivery import Delivery
        return Delivery(self, project_name, scm).submit(issue_number)
