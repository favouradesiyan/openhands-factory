"""Single coordinator: runs a job's stages in order, resumable from SQLite."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from .auth import check_profile
from .config import AcpProfile, ApiProfile, FactoryConfig, Profile
from .errors import ConfigError, StageBlocked
from .executors import AcpExecutor, ApiExecutor, Executor
from .state import StateStore, StageRow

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
    ):
        self.config, self.store = config, store
        self.executor_factory = executor_factory
        self.env = os.environ if env is None else env
        self.skip_preflight = skip_preflight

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
        )
        stored_task = self.store.job(job_id)["task"]
        if stored_task != task:
            raise ConfigError(
                f"job {job_id!r} already exists with a different task; "
                f"use a new job id or the original task text"
            )
        persistence_dir = Path(self.store.path).parent / "conversations" \
            if self.store.path != ":memory:" else None
        workspace = Path(project.workspace).expanduser().resolve()
        rows = {r.stage: r for r in self.store.stages(job_id)}
        previous: StageRow | None = None
        for stage in project.stages:
            row = rows[stage.name]
            if row.status == "completed":
                previous = row
                continue
            if row.status == "running":
                # The coordinator died mid-turn; that conversation is abandoned.
                self.store.mark_interrupted(job_id, stage.name)
            assignment = project.roles[stage.role]
            self.store.reassign(
                job_id, stage.name, assignment.profile,
                assignment.model or getattr(self.config.profiles[assignment.profile], "model", None),
            )
            row = next(r for r in self.store.stages(job_id) if r.stage == stage.name)
            profile = self.config.profiles[row.profile]
            try:
                if not self.skip_preflight:
                    check_profile(row.profile, profile, self.env)
                prompt = render(
                    stage.prompt,
                    task=task,
                    previous_stage=previous.stage if previous else "",
                    previous_output=(previous.output or "") if previous else "",
                )
                self.store.start_attempt(job_id, stage.name)
                result = self.executor_factory(row.profile, profile, self.env).run_stage(
                    prompt,
                    workspace,
                    row.model,
                    lambda cid, s=stage.name: self.store.record_conversation(
                        job_id, s, cid
                    ),
                    persistence_dir,
                )
            except StageBlocked as exc:
                self.store.block(job_id, stage.name, exc.code, str(exc))
                break
            except Exception as exc:  # persist, then stop: one stage at a time
                self.store.block(
                    job_id, stage.name, type(exc).__name__, f"{type(exc).__name__}: {exc}"
                )
                break
            self.store.complete(job_id, stage.name, result.output, result.evidence)
            previous = next(r for r in self.store.stages(job_id) if r.stage == stage.name)
        return self.store.stages(job_id)
